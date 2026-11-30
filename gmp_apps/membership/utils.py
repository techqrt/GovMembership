from typing import Any

from django.urls import reverse

from gmp.config import Configurations
from gmp_apps.member_documents.models import MemberDocument
from gmp_apps.member_documents.models.member_document import DocumentType
from gmp_apps.member_documents.utils import MemberDocumentUtils
from gmp_apps.membership.models import PermanentApplication, Referral
from gmp_apps.payments.models import Payment
from gmp_apps.membership.models.referral import ReferralStatus


class MembershipUtils:
    # snake_case column -> camelCase response key
    application_mapper: dict[str, str] = {
        'application_id': 'applicationId',
        'reason': 'reason',
        'status': 'status',
        'admin_remarks': 'adminRemarks',
        'created_date_time': 'createdDateTime',
        'reviewed_date_time': 'reviewedDateTime',
    }
    application_filter_columns: dict[str, str] = {'status': 'status'}
    application_sort_columns: dict[str, str] = {
        'applicationId': 'application_id', 'status': 'status', 'createdDateTime': 'created_date_time',
    }
    referral_filter_columns: dict[str, str] = {'status': 'status'}
    referral_sort_columns: dict[str, str] = {
        'referralId': 'referral_id', 'status': 'status', 'createdDateTime': 'created_date_time',
    }
    # ---------- referral ----------

    @staticmethod
    def member_referral_status(status: str) -> str:
        """Members never see the word 'flagged': fraud rules stay opaque."""
        return 'under_review' if status == ReferralStatus.FLAGGED else status

    @staticmethod
    def member_referral_row(referral: Referral) -> dict[str, Any]:
        return {
            'referralId': referral.referral_id,
            'referredFirstName': referral.referred.full_name.split(' ')[0],
            'status': MembershipUtils.member_referral_status(referral.status),
            'createdDateTime': referral.created_date_time,
            'verifiedDateTime': referral.verified_date_time,
        }

    # ---------- referral invite ----------

    invite_filter_columns: dict[str, str] = {'status': 'status'}
    invite_sort_columns: dict[str, str] = {
        'inviteId': 'invite_id', 'fullName': 'full_name', 'status': 'status', 'createdDateTime': 'created_date_time',
        'expiresAt': 'expires_at',
    }
    invite_search_columns: list[str] = ['full_name', 'email', 'mobile_number']

    @staticmethod
    def invite_row(invite: Any, referral_code: str) -> dict[str, Any]:
        return {
            'inviteId': invite.invite_id,
            'fullName': invite.full_name,
            'email': invite.email,
            'mobileNumber': invite.mobile_number,
            'status': invite.status,
            'expiresAt': invite.expires_at,
            'referralLink': MembershipUtils.referral_link(referral_code),
            'createdDateTime': invite.created_date_time,
        }

    # ---------- permanent application ----------

    @staticmethod
    def application_row(application: PermanentApplication) -> dict[str, Any]:
        row = {camel: getattr(application, column) for column, camel in MembershipUtils.application_mapper.items()}
        row['declarationAccepted'] = application.declaration_accepted
        row['documents'] = [MemberDocumentUtils.document_row(d) for d in application.documents.all()]   # prefetched by the callers
        return row

    # ---------- progress ----------

    @staticmethod
    def progress_data(user: Any) -> dict[str, Any]:
        """The member's level, referral code/link, referral progress and Permanent application state.
        Shared by the progress endpoint and the dashboard."""
        required = Configurations.active_referrals_required
        verified = Referral.verified_count(user.user_id)
        pending = Referral.objects.filter(referrer=user, status__in=[ReferralStatus.PENDING, ReferralStatus.FLAGGED]).count()
        latest = PermanentApplication.objects.filter(user=user).order_by('-created_date_time', '-pk').first()
        has_open = PermanentApplication.objects.filter(user=user, status='pending').exists()
        return {
            'membershipLevel': user.membership_level,
            'referralCode': user.referral_code,
            'referralLink': MembershipUtils.referral_link(user.referral_code),
            'verifiedReferrals': verified,
            'pendingReferrals': pending,
            'requiredReferrals': required,
            'remainingReferrals': max(required - verified, 0),
            # Reaching the required referrals only makes the member eligible: the level changes when the activation payment settles.
            'eligibleToActivate': Referral.eligible_to_activate(user),
            'trainingUnlocked': Payment.is_paid(user.user_id, 'training'),
            'activationAmount': f'{Configurations.activation_amount_rupees:.2f}',
            'canApplyForPermanent': user.membership_level == 'active' and not has_open,
            'permanentApplication': {'applicationId': latest.application_id, 'status': latest.status} if latest else None,
        }

    @staticmethod
    def id_card_data(user: Any) -> dict[str, Any]:
        """What a digital ID card shows, for the owner only. An explicit allow-list: no Aadhaar, PAN, email, mobile or address."""
        photo = MemberDocument.objects.filter(user=user, document_type=DocumentType.PROFILE_PHOTO).order_by('-created_date_time', '-pk').first()
        return {
            'fullName': user.full_name,
            'membershipId': user.membership_id,
            'membershipLevel': user.membership_level,
            'memberSince': user.created_date_time,
            'photo': {
                'documentId': photo.document_id, 'downloadUrl': f"{reverse('download_member_documents_document')}?document_id={photo.document_id}",
            } if photo else None,
        }

    @staticmethod
    def referral_link(referral_code: str) -> str:
        return f'{Configurations.referral_link_base_url}?ref={referral_code}'
