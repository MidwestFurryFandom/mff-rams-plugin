import logging
import math

from datetime import timedelta
from markupsafe import Markup
from pytz import UTC
from sqlalchemy import and_, or_, not_, String
from sqlalchemy.types import Boolean, Integer, Numeric
from sqlalchemy.dialects.postgresql.json import JSONB
from sqlalchemy.ext.mutable import MutableDict
from typing import ClassVar

from uber.models import Session
from uber.badge_funcs import get_real_badge_type
from uber.config import c
from uber.utils import add_opt, localized_now, remove_opt, normalize_email
from uber.models.types import (Choice, MultiChoice, DefaultColumn as Column, default_relationship as relationship,
                               DefaultField as Field, DefaultRelationship as Relationship)
from uber.decorators import cached_classproperty, classproperty, presave_adjustment
from uber.tasks.registration import update_receipt
from .tasks import check_pit_badge

log = logging.getLogger(__name__)

@Session.model_mixin
class SessionMixin:
    def all_panelists(self):
        return self.query(Attendee).filter(or_(
            Attendee.ribbon.contains(c.PANELIST_RIBBON),
            Attendee.ribbon == c.STAFF_RIBBON,
            Attendee.badge_type == c.GUEST_BADGE))\
            .order_by(Attendee.full_name).all()

    def update_badge(self, attendee):
        from uber.badge_funcs import needs_badge_num

        if attendee.checked_in:
            return

        badge_type = c.STAFF_BADGE if c.STAFF_RIBBON in attendee.ribbon_ints else get_real_badge_type(attendee.badge_type)
        lower_bound, upper_bound = c.BADGE_RANGES[badge_type]

        if attendee.active_badge and attendee.active_badge.attendee_id:
            if lower_bound <= attendee.badge_num <= upper_bound:
                return
            attendee.active_badge.unassign()
            self.add(attendee.active_badge)
        
        if needs_badge_num(attendee):
            new_badge = self.get_next_badge_num(badge_type)

            if not new_badge:
                return

            new_badge.assign(attendee.id)
            self.add(new_badge)


@Session.model_mixin
class Group:
    flexible_tables: bool = Field(sa_type=Boolean, default=False)
    suite_tables: int = Field(sa_type=Integer, default=0)
    power: int = Field(sa_column=Column(Choice(c.DEALER_POWER_OPTS)), default=-1)
    power_fee: int = Field(sa_type=Integer, default=0)
    power_usage: str = Field(sa_type=String, default='')
    location_preference: int = Field(sa_column=Column(Choice(c.DEALER_LOCATION_PREFERENCE_OPTS)), default=c.NONE)
    location: str = Field(sa_type=String, default='')
    additional_website: str = Field(sa_type=String, default='')
    table_fee: int = Field(sa_type=Integer, default=0)
    tax_number: str = Field(sa_type=String, default='')
    social_media: str = Field(sa_type=MutableDict.as_mutable(JSONB), default_factory=dict)
    review_notes: str = Field(sa_type=String, default='')
    mff_alumni: bool = Field(sa_type=Boolean, default=False)
    art_show_intent: bool = Field(sa_type=Boolean, default=False)
    adult_content: int = Field(sa_column=Column(Choice(c.DEALER_ADULT_OPTS, allow_unspecified=True)), default=0)
    ip_issues: int = Field(sa_column=Column(Choice(c.DEALER_IP_OPTS, allow_unspecified=True)), default=0)
    ip_issues_text: str = Field(sa_type=String, default='')
    other_cons: str = Field(sa_type=String, default='')
    shipping_boxes: bool = Field(sa_type=Boolean, default=False)
    agreed_to_dealer_policies: bool = Field(sa_type=Boolean, default=False)
    agreed_to_ip_policy: bool = Field(sa_type=Boolean, default=False)
    vehicle_access: bool = Field(sa_type=Boolean, default=False)
    display_height: str = Field(sa_type=String, default='')
    socials_checked: bool = Field(sa_type=Boolean, default=False)
    table_seen: bool = Field(sa_type=Boolean, default=False)
    ip_concerns: str = Field(sa_type=String, default='')
    other_concerns: str = Field(sa_type=String, default='')

    @cached_classproperty
    def import_fields(cls):
        return ['power', 'power_fee', 'power_usage', 'tax_number', 'mff_alumni', 'social_media',
                'additional_website', 'location_preference', 'adult_content', 'ip_issues',
                'ip_issues_text', 'vehicle_access', 'display_height']

    @presave_adjustment
    def guest_groups_approved(self):
        if self.leader and self.leader.badge_type == c.GUEST_BADGE and self.status == c.UNAPPROVED:
            self.status = c.APPROVED

    @presave_adjustment
    def unset_power(self):
        if self.power == -1 or not self.is_dealer:
            self.power = 0

    @presave_adjustment
    def set_power_fee(self):
        if self.auto_recalc:
            self.power_fee = self.power_fee if self.default_power_fee is None else self.default_power_fee

        if self.power_fee == None:
            self.power_fee = 0
        else:
            self.power_fee = int(self.power_fee)

    @presave_adjustment
    def float_table_to_int(self):
        # Fix some data weirdness with prior year groups
        self.tables = int(self.tables)

    @presave_adjustment
    def no_suite_no_suite_tables(self):
        if self.tables < 6:
            self.suite_tables = 0

    @presave_adjustment
    def blank_platform(self):
        if not self.social_media:
            return

        for num in ['1', '2', '3']:
            if not self.social_media.get('platform_' + num, None):
                self.social_media['username_' + num] = ''

    @presave_adjustment
    def set_none_location(self):
        if not self.location_preference:
            self.location_preference = c.NONE

    def get_social_media_url(self, num):
        num = str(num)
        platform = self.social_media.get('platform_' + num, None)
        if platform:
            username = self.social_media['username_' + num]
            if 'http' in username or '.com' in username:
                return username
            return c.DEALER_SOCIAL_MEDIA_URLS[platform] + username
        return ''

    @property
    def default_power_fee(self):
        power_level = -1 if self.power is None else int(self.power)
        return c.POWER_PRICES.get(power_level, None)
    
    def convert_to_shared(self, session):
        self.tables = 0
        self.power = 0
        self.power_fee = 0

        if len(self.floating) < abs(1 - self.badges):
            new_badges_count = self.badges - len(self.floating)
        else:
            new_badges_count = 1

        session.assign_badges(self, new_badges_count)

    @property
    def dealer_payment_due(self):
        if self.approved:
            approval_date = None
            if c.SIGNNOW_DEALER_FOLDER_ID or self.terms_conditions_doc:
                if not self.terms_conditions_doc:
                    return
                approval_date = self.terms_conditions_doc.created.astimezone(c.EVENT_TIMEZONE)
            else:
                approval_date = self.approved.astimezone(c.EVENT_TIMEZONE)

            return approval_date.replace(hour=23, minute=59, second=59, microsecond=59) + timedelta(c.DEALER_PAYMENT_DAYS)

    @property
    def dealer_payment_is_late(self):
        if self.dealer_payment_due:
            return localized_now() > self.dealer_payment_due

    @presave_adjustment
    def dealers_add_badges(self):
        if self.is_dealer and self.is_new:
            self.can_add = True

    @property
    def tables_repr(self):
        return c.TABLE_OPTS[int(self.tables) - 1][1] if self.tables \
            else "No Table"

    @property
    def dealer_max_badges(self):
        return c.MAX_DEALERS or min(math.ceil(self.tables) * 3, 12)

    @property
    def can_add_existing_badges(self):
        if self.is_dealer:
            return True

    @property
    def same_email_badges(self):
        emails = [a.email for a in self.attendees if not a.is_unassigned and not a.placeholder]
        return len(emails) != len(set(emails))


@Session.model_mixin
class ArtistMarketplaceApplication:
    MATCHING_DEALER_FIELDS: ClassVar = ['email_address', 'website', 'name', 'tax_number']


@Session.model_mixin
class Attendee:
    consent_form_email: str = Field(sa_type=String, default='')
    comped_reason: str = Field(sa_type=String, default='')
    fursuiting: bool = Field(sa_type=Boolean, default=False)
    accessibility_requests: str = Field(sa_type=MultiChoice(c.ACCESSIBILITY_SERVICE_OPTS), default='')
    other_accessibility_requests: str = Field(sa_type=String, default='') # Not currently used
    dietary_restrictions: str = Field(sa_type=String, default='')

    @classproperty
    def skip_placeholder_fields(self):
        return ['birthdate', 'age_group', 'ec_name', 'ec_phone', 'address1', 'city',
                'region', 'region_us', 'region_canada', 'zip_code', 'country', 'onsite_contact',
                'badge_printed_name', 'cellphone', 'confirm_email', 'legal_name', 'consent_form_email']

    @cached_classproperty
    def import_fields(cls):
        return ['comped_reason', 'fursuiting', 'dietary_restrictions']

    @presave_adjustment
    def save_group_cost(self):
        if self.group and self.group.auto_recalc and not self.is_new:
            try:
                self.group.cost = self.group.calc_default_cost()
            except Exception:
                log.exception("Problem when saving group cost from save_group_cost!")

    @presave_adjustment
    def never_spam(self):
        self.can_spam = False

    @presave_adjustment
    def check_pit_badge(self):
        if self.birthdate and self.age_now_or_at_con < 18 and self.managers and \
                self.badge_status != self.orig_value_of('badge_status'):
            check_pit_badge.delay(self.id)

    @presave_adjustment
    def kid_in_tow_badge(self):
        if self.age_now_or_at_con and self.age_now_or_at_con < 7 and (
                self.badge_type == c.ATTENDEE_BADGE or self.attendance_type == c.SINGLE_DAY):
            self.badge_type = c.KID_IN_TOW_BADGE

    @presave_adjustment
    def not_attending_need_not_pay(self):
        if self.badge_status == c.NOT_ATTENDING:
            self.paid = c.NEED_NOT_PAY
            self.comped_reason = "Automated: Not Attending badge status."

            if not self.is_new and self.session:
                update_receipt(self.id, {'paid': c.NEED_NOT_PAY}, session=self.session)

    def calculate_badge_cost(self, use_promo_code=False, include_price_override=True):
        # Adds overrides for a couple special cases where a badge should be free
        if self.paid == c.NEED_NOT_PAY or self.badge_status == c.NOT_ATTENDING or \
                self.badge_type in [c.PARENT_IN_TOW_BADGE, c.KID_IN_TOW_BADGE]:
            return 0
        elif self.overridden_price is not None and include_price_override:
            return self.overridden_price
        elif self.is_dealer:
            return c.DEALER_BADGE_PRICE
        elif self.promo_code_groups or (self.group and self.group.cost and self.paid == c.PAID_BY_GROUP):
            return c.get_group_price()
        else:
            cost = self.new_badge_cost

        if c.BADGE_PROMO_CODES_ENABLED and self.promo_code and use_promo_code:
            return self.promo_code.calculate_discounted_price(cost)
        else:
            return cost

    @presave_adjustment
    def staffing_badge_and_ribbon_adjustments(self):
        if self.badge_type == c.STAFF_BADGE or c.STAFF_RIBBON in self.ribbon_ints:
            self.ribbon = remove_opt(self.ribbon_ints, c.VOLUNTEER_RIBBON)

        elif self.staffing and self.badge_type != c.STAFF_BADGE \
                and c.STAFF_RIBBON not in self.ribbon_ints and c.VOLUNTEER_RIBBON not in self.ribbon_ints:
            self.ribbon = add_opt(self.ribbon_ints, c.VOLUNTEER_RIBBON)

        if self.badge_type == c.STAFF_BADGE or c.STAFF_RIBBON in self.ribbon_ints:
            self.staffing = True
            if not self.overridden_price and self.paid in [c.NOT_PAID, c.PAID_BY_GROUP]:
                self.paid = c.NEED_NOT_PAY

        if self.badge_num and self.badge_num in range(c.BADGE_RANGES[c.STAFF_BADGE][0],
                                                      c.BADGE_RANGES[c.STAFF_BADGE][1]
                                                ) and self.badge_status == c.IMPORTED_STATUS and self.badge_type != c.STAFF_BADGE:
            self.ribbon = add_opt(self.ribbon_ints, c.STAFF_RIBBON)

    @presave_adjustment
    def badge_adjustments(self):
        from uber.badge_funcs import needs_badge_num

        if self.badge_type == c.PSEUDO_DEALER_BADGE:
            self.ribbon = add_opt(self.ribbon_ints, c.DEALER_RIBBON)

        self.badge_type = self.badge_type_real

        old_type = self.orig_value_of('badge_type')

        if (old_type != self.badge_type and c.STAFF_RIBBON not in self.ribbon_ints) or needs_badge_num(self) and not self.badge_num:
            self.session.update_badge(self)

    def cc_emails_for_ident(self, ident=''):
        if ident == 'under_18_parental_consent_reminder' and self.email != self.consent_form_email:
            return self.consent_form_email

    def undo_extras(self):
        receipt = self.active_receipt
        if receipt and receipt.payment_total and receipt.payment_total != receipt.pending_total:
            return "Could not undo extras, this attendee has payments recorded!"
        self.amount_extra = 0
        self.extra_donation = 0
        if self.badge_type in c.BADGE_TYPE_PRICES:
            if c.STAFF_RIBBON in self.ribbon_ints:
                self.badge_type = c.STAFF_BADGE
            else:
                self.badge_type = c.ATTENDEE_BADGE

    @property
    def needs_comped_reason(self):
        return not self.comped_reason and self.badge_type not in [
            c.KID_IN_TOW_BADGE, c.PARENT_IN_TOW_BADGE, c.STAFF_BADGE] and abs(self.age_discount) < self.new_badge_cost and (
                c.STAFF_RIBBON not in self.ribbon_ints) and (
                    not self.promo_code and not self.promo_code_code and not self.promo_code_code_val)

    @property
    def cannot_abandon_badge_reason(self):
        return self.cannot_abandon_badge_check()
    
    def cannot_abandon_badge_check(self, including_last_adult=True):
        from uber.custom_tags import email_only
        if self.checked_in:
            return "This badge has already been picked up."
        if self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
            return f"Please contact hr@furfest.org to cancel or defer your badge."
        if self.badge_type in c.BADGE_TYPE_PRICES and c.AFTER_EPOCH:
            return f"Upgraded badges cannot be cancelled after the event starts. \
                Please contact {email_only(c.REGDESK_EMAIL)} for a partial refund."

        reason = ""
        if c.ATTENDEE_ACCOUNTS_ENABLED and self.managers and including_last_adult:
            account = self.managers[0]
            other_adult_badges = [a for a in account.valid_adults if a.id != self.id]
            if account.badges_needing_adults and not other_adult_badges:
                reason = f"You cannot cancel the last adult badge on an account with an attendee under {c.ACCOMPANYING_ADULT_AGE}."

        if not reason:
            if self.paid == c.NEED_NOT_PAY and not self.promo_code and self.badge_type not in [c.PARENT_IN_TOW_BADGE,
                                                                                               c.KID_IN_TOW_BADGE]:
                reason = "You cannot abandon a comped badge."
            elif self.is_group_leader and self.group.is_valid:
                reason = f"As a leader of a group, you cannot {'abandon' if not self.group.cost else 'refund'} your badge."
            elif self.amount_paid:
                reason = self.cannot_self_service_refund_reason
                if reason and ("Refunds will open" in reason or "Refunds are no longer" in reason):
                    return reason

        if reason:
            return reason + " Please {} contact us at {}{}.".format(
                "transfer your badge instead or" if self.is_transferable else "",
                email_only(c.REGDESK_EMAIL),
                " to cancel your badge")
        
        if self.art_show_application and self.art_show_application.is_valid:
            return f"Please contact {email_only(c.ART_SHOW_EMAIL)} to cancel your art show application first."
        if self.art_agent_apps and any(app.is_valid for app in self.art_agent_apps):
            return "Please ask the artist you're agenting for to {} first.".format(
                "assign a new agent" if c.ONE_AGENT_PER_APP else "unassign you as an agent."
            )

    @property
    def ribbon_labels(self):
        ints = self.ribbon_ints
        labels = dict(self.get_field('ribbon').type.choices)
        if len(ints) > 0 and isinstance(labels[ints[0]], dict):
            return_labels = [labels[i].get('name', '') for i in ints]
        else:
            return_labels = sorted(labels[i] for i in ints)

        return [label for label in return_labels if label != c.RIBBONS[c.VOLUNTEER_RIBBON]]

    @property
    def ribbon_and_or_badge(self):
        ribbon_labels = self.ribbon_labels
        if self.badge_type == c.STAFF_BADGE and c.STAFF_RIBBON in self.ribbon_ints:
            ribbon_labels.remove(c.RIBBONS[c.STAFF_RIBBON])
        if self.ribbon and self.badge_type != c.ATTENDEE_BADGE:
            return ' / '.join([self.badge_type_label] + ribbon_labels)
        elif self.ribbon:
            return ' / '.join(ribbon_labels)
        else:
            return self.badge_type_label

    @property
    def shift_signups_start(self):
        return c.SHIFTS_CREATED if self.badge_type == c.STAFF_BADGE or c.STAFF_RIBBON in self.ribbon_ints else c.VOLUNTEER_SIGNUPS_START

    @property
    def attendance_type(self):
        if self.badge_type == c.ONE_DAY_BADGE or self.is_presold_oneday:
            return c.SINGLE_DAY
        elif self.badge_type == c.PARENT_IN_TOW_BADGE:
            return c.PARENT_IN_TOW_BADGE
        return c.WEEKEND

    @property
    def available_attendance_type_opts(self):
        if self.is_new or self.is_unpaid:
            attendance_types = []
            if self.badge_type == c.PARENT_IN_TOW_BADGE:
                attendance_types.append({
                    'name': c.BADGES[c.PARENT_IN_TOW_BADGE],
                    'desc': "A complimentary badge to accompany a paid attendee under 17.",
                    'value': c.PARENT_IN_TOW_BADGE,
                })
            attendance_types.extend(c.FORMATTED_ATTENDANCE_TYPES)
            return attendance_types

        attendance_types = [{
            'name': c.ATTENDANCE_TYPES[c.WEEKEND],
            'desc': "Allows access to the convention for its duration.",
            'value': c.WEEKEND,
        }]
        if self.attendance_type == c.SINGLE_DAY:
            attendance_types.append({
            'name': c.ATTENDANCE_TYPES[c.SINGLE_DAY],
            'desc': "Allows access to the convention for one day.",
            'value': c.SINGLE_DAY,
            })
        return attendance_types

    @property
    def check_in_notes(self):
        notes = []
        if self.age_now_or_at_con < c.ACCOMPANYING_ADULT_AGE:
            notes.append(f"All attendees under {c.ACCOMPANYING_ADULT_AGE} MUST check in with an accompanying adult. "
                         f"Please confirm below that {self.full_name} has an accompanying adult checking in with them.")
        elif self.age_group_conf['consent_form']:
            notes.append(f"Before checking {self.full_name} in, if they are attending unaccompanied, \
                         please collect a signed parental consent form, which must be notarized. \
                         Otherwise, please ensure they are checking in with an accompanying adult.")

        if self.regdesk_info:
            notes.append(self.regdesk_info)

        return "<br/><br/>".join(notes)

    @property
    def paid_for_a_shirt(self):
        return self.badge_type in [c.SPONSOR_BADGE, c.SHINY_BADGE]

    @property
    def staffing_or_will_be(self):
        return self.staffing or self.badge_type == c.STAFF_BADGE \
               or c.VOLUNTEER_RIBBON in self.ribbon_ints or c.STAFF_RIBBON in self.ribbon_ints

    @property
    def merch_items(self):
        """
        Here is the business logic surrounding shirts:
        - People who kick in enough to get a shirt get an event shirt.
        - People with staff badges get a configurable number of staff shirts.
        - Volunteers who meet the requirements get a complementary event shirt
            (NOT a staff shirt).

        If the c.SEPARATE_STAFF_SWAG setting is true, then this excludes staff
        merch; see the staff_merch property.

        This property returns a list containing strings and sub-lists of each
        donation tier with multiple sub-items, e.g.
            [
                'tshirt',
                'Supporter Pack',
                [
                    'Swag Bag',
                    'Badge Holder'
                ],
                'Season Pass Certificate'
            ]
        """
        merch = []
        for amount, desc in sorted(c.DONATION_TIERS.items()):
            if amount and self.amount_extra >= amount:
                merch.append(desc)
                items = c.DONATION_TIER_ITEMS.get(amount, [])
                if len(items) == 1:
                    merch[-1] = items[0]
                elif len(items) > 1:
                    merch.append(items)

        if self.num_event_shirts_owed == 1 and not self.paid_for_a_shirt:
            merch.append('A T-shirt')
        elif self.num_event_shirts_owed > 1:
            merch.append('A 2nd T-Shirt')

        if merch and self.volunteer_event_shirt_eligible and not self.volunteer_event_shirt_earned:
            merch[-1] += (
                ' (this volunteer must work at least {} hours or they will be reported for picking up their shirt)'
                .format(c.HOURS_FOR_SHIRT))
        
        if self.badge_type == c.SPONSOR_BADGE:
            merch.append('Sponsor merch')
        if self.badge_type == c.SHINY_BADGE:
            merch.append('Shiny Sponsor merch')

        if not c.SEPARATE_STAFF_MERCH:
            merch.extend(self.staff_merch_items)

        if self.extra_merch:
            merch.append(self.extra_merch)

        return merch
    
    @property
    def has_personalized_badge(self):
        return True

    @property
    def staff_hotel_lottery_eligible(self):
        return self.badge_type == c.STAFF_BADGE or c.STAFF_RIBBON in self.ribbon_ints


@Session.model_mixin
class AttendeeAccount:
    @property
    def default_group_email(self):
        local, domain = normalize_email(self.email, split_address=True)
        if domain not in c.SSO_EMAIL_DOMAINS:
            return self.email
        return ''
    
    @property
    def pit_badge(self):
        for attendee in self.valid_attendees + self.pending_attendees:
            if attendee.badge_type == c.PARENT_IN_TOW_BADGE:
                return attendee

    @property
    def pit_eligible(self):
        return self.paid_minors and not self.pit_badge
    
    @property
    def paid_minors(self):
        paid_minors = []
        for minor in [a for a in self.valid_attendees if a.birthdate and a.age_now_or_at_con < 18]:
            if minor.badge_cost and minor.is_paid and minor.badge_status != c.NOT_ATTENDING:
                paid_minors.append(minor)
        return paid_minors

    @property
    def hotel_eligible_dealers(self):
        return [attendee for attendee in self.hotel_eligible_attendees if attendee.is_dealer and
                attendee.badge_status != c.UNAPPROVED_DEALER_STATUS]

    @property
    def hotel_eligible_staff(self):
        return [a for a in self.valid_attendees if (a.badge_type == c.STAFF_BADGE or c.STAFF_RIBBON in a.ribbon_ints)
                and not a.is_unassigned and  a.badge_status not in [c.REFUNDED_STATUS, c.NOT_ATTENDING,
                                                                    c.DEFERRED_STATUS, c.WATCHED_STATUS]]


@Session.model_mixin
class AdminAccount:
    @property
    def can_create_badges(self):
        return any([group.has_full_access('reg_admin') for group in self.unbound_access_groups])