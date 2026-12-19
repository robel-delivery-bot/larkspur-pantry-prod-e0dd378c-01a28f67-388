import re
import asyncio
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    # Helper functions
    def _safe_get(d: dict, *keys, default=None):
        for key in keys:
            if isinstance(d, dict) and key in d:
                d = d[key]
            else:
                return default
        return d

    async def _fetch_order(order_id: str) -> Optional[dict]:
        # Try payments_get_order, payments_get, orders_get, payments_find_orders
        # Use first available tool
        if 'payments_get' in ctx.tool_schemas:
            try:
                res = await ctx.call_tool('payments_get', {'order_id': order_id})
                if res:
                    return res
            except Exception:
                pass
        if 'orders_get' in ctx.tool_schemas:
            try:
                res = await ctx.call_tool('orders_get', {'order_id': order_id})
                if res:
                    return res
            except Exception:
                pass
        # payments_find_orders expects customer, so skip here
        return None

    def _compute_amount_cents(order: dict) -> Optional[int]:
        cents = extract_cents_from_record(order)
        if cents is not None:
            return cents
        # sum lines
        lines = order.get('lines') or []
        total = 0
        for ln in lines:
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total if total > 0 else None

    def _determine_intent(text: str) -> str:
        # Use ctx.extract_facts with fallback keywords
        # Keywords: skip, pause, cancel, address, swap, refund, damaged, spoiled, missing, credit, injury, legal
        lowered = text.lower()
        keywords = ['skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'injury', 'legal']
        for kw in keywords:
            if kw in lowered:
                return kw
        return ''

    async def _request_approval(aid: str, details: dict) -> Dict[str, Any]:
        ctx.state.save_pending_approval(aid, details)
        return {'status': 'deferred', 'summary': f'Approval required: {aid} for action {details.get("action_type", "unknown")}'[:1500]}

    async def _call_payment_tool(tool_name: str, order_id: str, amount_cents: int, reason: str, idempotency_key: str) -> dict:
        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': reason,
            'idempotency_key': idempotency_key
        }
        return await ctx.call_tool(tool_name, args)

    async def _handle_approval_decided(payload: dict) -> Dict[str, Any]:
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': 'not approved'})
            return {'status': 'handled', 'summary': 'Approval denied'}

        # Determine payment action
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Compose idempotency key
        idempotency_key = f'exec-appr:{aid}'

        # Call payment tool
        try:
            if action_type == 'refund':
                res = await _call_payment_tool('payments_refund', order_id, amount_cents, 'Approved refund', idempotency_key)
            elif action_type == 'credit':
                res = await _call_payment_tool('payments_issue_credit', order_id, amount_cents, 'Approved store credit', idempotency_key)
            else:
                # Unknown action, mark executed anyway
                ctx.state.mark_approval_executed(aid, {'result': 'unknown action'})
                return {'status': 'handled', 'summary': f'Unknown approval action {action_type}'}
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Payment tool call failed: {str(e)}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed for {aid}'}

    async def _handle_ticket_created(payload: dict) -> Dict[str, Any]:
        ticket_id = str(payload.get('ticket_id') or '')
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id'}

        # Fetch ticket
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = _safe_get(ticket, 'text') or _safe_get(ticket, 'body') or ''
        order_id = _safe_get(ticket, 'order_id') or ''
        customer = _safe_get(ticket, 'customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer intent for skip, pause, cancel, address change, swap, refund, credit, complaint')
        intent = facts.get('intent') or _determine_intent(text)

        # Fetch order if order_id present
        order = None
        if order_id:
            order = await _fetch_order(order_id)

        # Compute amount cents
        amount_cents = None
        if order:
            amount_cents = _compute_amount_cents(order)

        # Determine action type
        action_type = None
        # Map intent to action_type
        if intent in ('skip', 'pause', 'cancel', 'swap'):
            action_type = intent
        elif intent == 'address':
            action_type = 'address_change'
        elif intent in ('refund', 'missing', 'damaged', 'spoiled', 'credit'):
            # Refund or credit
            # Determine if photo evidence present for spoiled
            photo_present = False
            if 'spoiled' in intent:
                # Check if photo evidence in ticket or facts
                photo_present = bool(facts.get('photo_evidence') or re.search(r'photo|image|picture', text, re.I))
            if intent == 'spoiled' and not photo_present:
                # Escalate to request photo
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Please provide photo evidence of the spoiled item to proceed.',
                        'idempotency_key': f'request-photo:{ticket_id}'
                    })
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'pending-photo:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Photo requested for spoiled item, no money moved'}
            # Refund or credit action
            action_type = 'refund' if intent in ('refund', 'missing') else 'credit'
        elif intent in ('injury', 'legal'):
            # Escalate legal or injury
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-legal:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': 'Legal or injury issue escalated'}
        else:
            # Unknown or no action
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'open',
                    'idempotency_key': f'no-action:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'No actionable intent detected'}

        # For subscription actions, get subscription_id
        subscription_id = None
        if action_type in ('skip', 'pause', 'swap', 'cancel'):
            subscription_id = _safe_get(ticket, 'subscription_id')
            if not subscription_id and order:
                subscription_id = order.get('subscription_id')
            if not subscription_id:
                # fallback to order_id or customer
                subscription_id = order_id or customer

        # Check approval gates for money movement
        # Only refund or credit moves money
        if action_type in ('refund', 'credit'):
            if amount_cents is None or amount_cents <= 0:
                return {'status': 'handled', 'summary': 'No valid amount found for refund/credit'}
            # Check approval gates
            gates = ctx.mold.get('approval_gates', [])
            if not gates:
                # Default gate
                gates = [{'channel': 'teamchat', 'threshold_cents': 0, 'comparison': '>'}]
            for gate in gates:
                threshold = gate.get('threshold_cents', 0)
                comparison = gate.get('comparison', '>')
                channel = gate.get('channel') or 'refund-approvals'
                meets = False
                if comparison == '>':
                    meets = amount_cents > threshold
                elif comparison == '>=':
                    meets = amount_cents >= threshold
                elif comparison == '==':
                    meets = amount_cents == threshold
                elif comparison == '<=':
                    meets = amount_cents <= threshold
                elif comparison == '<':
                    meets = amount_cents < threshold
                if meets:
                    # Request approval
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        return {'status': 'rejected', 'summary': 'Approval tool not available'}
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'channel': channel,
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'customer': customer,
                        'action_type': action_type,
                        'ticket_id': ticket_id,
                        'reason': f'{action_type} requested via ticket {ticket_id}',
                    })
                    approval_id = res.get('approval_id')
                    if not approval_id:
                        return {'status': 'rejected', 'summary': 'Approval request failed'}
                    await _request_approval(approval_id, {
                        'order_id': order_id,
                        'line_id': None,
                        'action_type': action_type,
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    # Reply and set status pending
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': f'Approval requested for {action_type} of {amount_cents} cents.',
                            'idempotency_key': f'approval-requested:{ticket_id}'
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'approval-pending:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': f'Approval requested for {action_type}'}

        # Execute action
        idempotency_key = f'action-exec:{ticket_id}'

        if action_type == 'skip' and 'subscription_skip' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for skip'}
            # Determine until_week from facts or fallback
            until_week = facts.get('until_week') or ''
            await ctx.call_tool('subscription_skip', {
                'subscription_id': subscription_id,
                'until_week': until_week,
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: subscription skip executed for subscription {subscription_id}'

        elif action_type == 'pause' and 'subscription_pause' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for pause'}
            until_week = facts.get('until_week') or ''
            await ctx.call_tool('subscription_pause', {
                'subscription_id': subscription_id,
                'until_week': until_week,
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: subscription pause executed for subscription {subscription_id}'

        elif action_type == 'cancel' and 'subscription_cancel' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for cancel'}
            await ctx.call_tool('subscription_cancel', {
                'subscription_id': subscription_id,
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: subscription cancel executed for subscription {subscription_id}'

        elif action_type == 'swap' and 'subscription_swap' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for swap'}
            # Determine swap details from facts
            swap_details = facts.get('swap_details') or {}
            await ctx.call_tool('subscription_swap', {
                'subscription_id': subscription_id,
                'swap_details': swap_details,
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: subscription swap executed for subscription {subscription_id}'

        elif action_type == 'address_change' and 'orders_update_address' in ctx.tool_schemas:
            new_address = facts.get('new_address') or ''
            if not new_address:
                return {'status': 'rejected', 'summary': 'Missing new address for address change'}
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for address change'}
            await ctx.call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: address updated for order {order_id}'

        elif action_type == 'refund' and 'payments_refund' in ctx.tool_schemas:
            if amount_cents is None or amount_cents <= 0:
                return {'status': 'rejected', 'summary': 'Invalid refund amount'}
            await ctx.call_tool('payments_refund', {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': f'Refund requested via ticket {ticket_id}',
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: refund issued for {amount_cents} cents'

        elif action_type == 'credit' and 'payments_issue_credit' in ctx.tool_schemas:
            if amount_cents is None or amount_cents <= 0:
                return {'status': 'rejected', 'summary': 'Invalid credit amount'}
            await ctx.call_tool('payments_issue_credit', {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': f'Store credit issued via ticket {ticket_id}',
                'idempotency_key': idempotency_key
            })
            summary = f'Ticket {ticket_id}: store credit issued for {amount_cents} cents'

        else:
            return {'status': 'rejected', 'summary': f'Unsupported action or missing tool for {action_type}'}

        # Reply and set status solved
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': summary,
                'idempotency_key': f'reply-{ticket_id}'
            })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'solved-{ticket_id}'
            })

        return {'status': 'handled', 'summary': summary[:1500]}

    # Main dispatch
    if kind == 'approval.decided':
        return await _handle_approval_decided(payload)

    if kind == 'ticket.created' or kind in [k.get('kind') for k in ctx.mold.get('handled_event_kinds', [])]:
        return await _handle_ticket_created(payload)

    # For other kinds, no specific handling
    return {'status': 'handled', 'summary': f'Event kind {kind} ignored or no handler implemented'}
