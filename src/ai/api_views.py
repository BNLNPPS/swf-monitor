"""AI app REST surface: propose / decide / delete for the proposal list.

Thin peers over ``ai.services`` — the same auth stack as the PCS API
(tunnel, session, token). The propose verb is the only mutation surface AI
clients get; decide demands an authenticated human.
"""
from rest_framework import status
from rest_framework.authentication import (
    SessionAuthentication, TokenAuthentication,
)
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from monitor_app.middleware import TunnelAuthentication
from pcs.services import ServiceError

from . import services


class _AiApiView(APIView):
    authentication_classes = [TunnelAuthentication, SessionAuthentication,
                              TokenAuthentication]
    permission_classes = [IsAuthenticated]


class ProposalProposeView(_AiApiView):
    def post(self, request):
        """Create AI proposals (AI_PROPOSALS.md), by ``action``:
        propagation (default; ``names``, ``state``, ``comment``,
        ``replaced_by``), ping (``items``: title, due, lead_days, owner,
        note, url, comment), or ping_fulfil (``ping_id``, ``comment``);
        plus ``proposer``, ``scan_version``, ``batch_id``.
        """
        action = (request.data.get('action') or 'propagation').strip()
        try:
            if action == 'ping':
                result = services.propose_pings(
                    request.data.get('items') or [],
                    proposer=request.data.get('proposer', ''),
                    batch_id=request.data.get('batch_id', ''),
                    created_by=request.user.username)
                return Response(result, status=status.HTTP_200_OK)
            if action == 'standard_config':
                result = services.propose_standard_configs(
                    request.data.get('items') or [],
                    proposer=request.data.get('proposer', ''),
                    batch_id=request.data.get('batch_id', ''),
                    created_by=request.user.username)
                return Response(result, status=status.HTTP_200_OK)
            if action == 'registered_sample':
                result = services.propose_registered_samples(
                    request.data.get('items') or [],
                    proposer=request.data.get('proposer', ''),
                    batch_id=request.data.get('batch_id', ''),
                    created_by=request.user.username)
                return Response(result, status=status.HTTP_200_OK)
            if action == 'ping_fulfil':
                result = services.propose_ping_fulfil(
                    request.data.get('ping_id', ''),
                    request.data.get('comment', ''),
                    proposer=request.data.get('proposer', ''),
                    batch_id=request.data.get('batch_id', ''),
                    created_by=request.user.username)
                return Response(result, status=status.HTTP_200_OK)
            result = services.propose_propagation(
                request.data.get('names') or [],
                request.data.get('state'),
                request.data.get('comment'),
                replaced_by=request.data.get('replaced_by', ''),
                proposer=request.data.get('proposer', ''),
                scan_version=request.data.get('scan_version', 1),
                batch_id=request.data.get('batch_id', ''),
                created_by=request.user.username,
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_200_OK)


PLAN_DENIAL_REFUSAL = ('Denying a campaign-plan proposal, or undoing its denial, '
                       'decides the row, which the physics analysis coordinators '
                       '(PAC) and operations do. Your account holds neither '
                       'role; an administrator can grant it on the User admin page.')


class ProposalDecideView(_AiApiView):
    def post(self, request):
        """Approve or deny pending AI proposals.

        Body: ``names`` and/or ``ids``, ``decision`` ('approve' | 'deny'),
        ``quality`` (optional: wrong | poor | ok | good), ``filter``
        (optional audit record of the selecting filter).

        Approving a campaign-plan proposal sets its target events and
        priority, and denying one decides its row as much: a denied row
        gets no edition when the campaign is populated. A person does
        either only with the PAC or operations role (swf-monitor
        docs/AUTHORITY.md); the check is the priority endpoints' own
        (``pcs.api_views._priority_refusal``).
        """
        decision = (request.data.get('decision') or '').strip()
        if decision in ('approve', 'deny'):
            from pcs.api_views import PLAN_APPROVAL_REFUSAL, _priority_refusal
            if services.selects_campaign_plan(
                    request.data.get('names') or [],
                    request.data.get('ids') or []):
                refused = _priority_refusal(
                    request, PLAN_APPROVAL_REFUSAL if decision == 'approve'
                    else PLAN_DENIAL_REFUSAL)
                if refused is not None:
                    return refused
        try:
            result = services.proposal_decide(
                request.data.get('names') or [],
                request.data.get('decision'),
                decided_by=request.user.username,
                quality=request.data.get('quality', ''),
                filter_state=request.data.get('filter', ''),
                proposal_ids=request.data.get('ids') or [],
                # Reviewer amendments for campaign-plan proposals:
                # {proposal id: {target_events, priority}}.
                amendments=request.data.get('amendments') or {},
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        except (TypeError, ValueError):
            return Response({'detail': 'ids must be integers'},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_200_OK)


class ProposalUndoView(_AiApiView):
    def post(self, request):
        """Undo executed AI proposals — the compensating action.

        Body: ``names`` and/or ``ids`` (selection mirrors decide).
        Restores the prior state captured at propose time through the
        same executor, origin-stamped ``undo``; expired offers (record
        moved on) are counted in ``moved``, never silently skipped.
        Undoing a campaign-plan proposal sets target events and priority
        back, and undoing a denial reopens the row, so either takes the
        PAC or operations role, as approving and denying do.
        """
        from pcs.api_views import PLAN_APPROVAL_REFUSAL, _priority_refusal
        names = request.data.get('names') or []
        ids = request.data.get('ids') or []
        if services.selects_campaign_plan(names, ids, status='executed'):
            refused = _priority_refusal(request, PLAN_APPROVAL_REFUSAL)
            if refused is not None:
                return refused
        elif services.selects_campaign_plan(names, ids, status='denied'):
            refused = _priority_refusal(request, PLAN_DENIAL_REFUSAL)
            if refused is not None:
                return refused
        try:
            result = services.proposal_undo(
                request.data.get('names') or [],
                undone_by=request.user.username,
                proposal_ids=request.data.get('ids') or [],
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        except (TypeError, ValueError):
            return Response({'detail': 'ids must be integers'},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_200_OK)


class NarrativeSaveView(_AiApiView):
    def post(self, request):
        """Save an edited narrative as a new corun-ai version.

        Body: ``group_id``, ``content``. Title, status, tags, and data are
        carried over from the current version — editing revises content;
        publication (status change) is a separate deliberate act.
        """
        from monitor_app.epicprod_logging import log_epicprod_action

        from .corun_client import CorunAPIError, CorunClient

        group_id = (request.data.get('group_id') or '').strip()
        content = request.data.get('content') or ''
        if not group_id or not content.strip():
            return Response({'detail': 'group_id and content are required'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            client = CorunClient()
            current = client.get_page(group_id)
            data = dict(current.get('data') or {})
            data['author'] = request.user.username
            data['ui_visible'] = True
            result = client.create_version(
                group_id,
                content=content,
                title=current.get('title', ''),
                status=current.get('status', 'draft'),
                data=data,
                tags=current.get('tags') or [],
            )
        except CorunAPIError as exc:
            return Response({'detail': str(exc)},
                            status=status.HTTP_502_BAD_GATEWAY)
        name = (current.get('data') or {}).get('name', current.get('title', ''))
        log_epicprod_action(
            'web', 'narrative_edited',
            subject_type='narrative',
            subject_key=name,
            username=request.user.username,
            sublevel='normal', live_default=False,
            message=f'narrative {name} revised to version {result.get("version")}',
            version=result.get('version'),
        )
        return Response({'version': result.get('version')},
                        status=status.HTTP_200_OK)


class NarrativeCommentView(_AiApiView):
    def post(self, request):
        """Post a comment on a narrative — the non-intrusive contribution
        path beside direct editing. Body: ``group_id``, ``content``."""
        from monitor_app.epicprod_logging import log_epicprod_action

        from .corun_client import CorunAPIError, CorunClient

        group_id = (request.data.get('group_id') or '').strip()
        content = (request.data.get('content') or '').strip()
        if not group_id or not content:
            return Response({'detail': 'group_id and content are required'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            client = CorunClient()
            current = client.get_page(group_id)
            client.create_comment(group_id, content=content,
                                  data={'author': request.user.username})
        except CorunAPIError as exc:
            return Response({'detail': str(exc)},
                            status=status.HTTP_502_BAD_GATEWAY)
        name = (current.get('data') or {}).get('name', current.get('title', ''))
        log_epicprod_action(
            'web', 'narrative_commented',
            subject_type='narrative',
            subject_key=name,
            username=request.user.username,
            sublevel='normal', live_default=True,
            message=f'comment on narrative {name}',
        )
        return Response({'ok': True}, status=status.HTTP_200_OK)


class ProposalRemoveSupersededView(_AiApiView):
    def post(self, request):
        """Delete the withdrawn nightly copies of later proposals of the same
        change and give each survivor the date it was first made
        (services.proposal_remove_superseded)."""
        try:
            result = services.proposal_remove_superseded(deleted_by=request.user.username)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_200_OK)


class ProposalDeleteView(_AiApiView):
    def post(self, request):
        """Delete AI proposal list rows (operator housekeeping). Body: ids."""
        try:
            result = services.proposal_delete(
                request.data.get('ids') or [],
                deleted_by=request.user.username,
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        except (TypeError, ValueError):
            return Response({'detail': 'ids must be integers'},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_200_OK)
