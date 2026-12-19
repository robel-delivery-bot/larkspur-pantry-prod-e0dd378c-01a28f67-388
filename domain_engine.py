import re
import asyncio
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    tool_schemas = ctx.tool_schemas

    # Helper: safe tool call with validation
    async def call_tool(name: str, args: Dict[str, Any]) -> Any:
        if name not in tool_schemas:
            raise RuntimeError(f"Tool {name} not available")
        return await ctx.call_tool(name, args)

    # Helper: get order info from available tools
    async def get_order(order_id: str) -> Optional[Dict[str, Any]]:
        # Try payments_get_order or payments_get or orders_get or payments_find_orders
        # payments_find_orders not in tool_schemas here, so skip
        if 'payments_get' in tool_schemas:
            res = await call_tool('payments_get', {'order_id': order_id})
            if res:
                return res
        if 'orders_get' in tool_schemas:
            res = await call_tool('orders_get', {'order_id': order_id})
            if res:
                return res
        return None

    # Helper: get subscription_id from ticket or order or fallback
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]], order_id: str, customer: str) -> Optional[str]:
        if ticket.get('subscription_id'):
            return ticket['subscription_id']
        if order and order.get('subscription_id'):
            return order['subscription_id']
        # fallback to order_id or customer
        return None

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, action_type: str, order_id: str, line_id: Optional[str], customer: str) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            channel = gate.get('channel') or 'refund-approvals'
            if comparison == '>':
                if amount_cents > threshold:
                    # Request approval
                    if 'teamchat_request_approval' not in tool_schemas:
                        continue
                    res = await call_tool('teamchat_request_approval', {
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'line_id': line_id or '',
                        'customer': customer,
                        'action_type': action_type,
                        'channel': channel,
                        'idempotency_key': f'req-appr:{order_id}:{line_id or ""}:{action_type}'
                    })
                    aid = res.get('approval_id')
                    if aid:
                        ctx.state.save_pending_approval(aid, {
                            'order_id': order_id,
                            'line_id': line_id,
                            'action_type': action_type,
                            'amount_cents': amount_cents,
                            'customer': customer
                        })
                        return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}'}
        return None

    # Helper: extract intent keywords from text
    def extract_intent(text: str) -> str:
        text_l = text.lower()
        # Keywords prioritized
        if any(k in text_l for k in ['skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'injury', 'legal', 'complaint', 'complain']):
            if 'skip' in text_l:
                return 'skip'
            if 'pause' in text_l:
                return 'pause'
            if 'cancel' in text_l:
                return 'cancel'
            if 'address' in text_l:
                return 'address'
            if 'swap' in text_l:
                return 'swap'
            if 'refund' in text_l or 'missing' in text_l or 'damaged' in text_l or 'spoiled' in text_l or 'credit' in text_l:
                return 'refund'
            if 'complaint' in text_l or 'complain' in text_l:
                return 'complaint'
        return 'unknown'

    # Helper: get cents from order or lines
    def get_order_cents(order: Dict[str, Any]) -> Optional[int]:
        cents = extract_cents_from_record(order)
        if cents is None:
            cents = 0
            for ln in order.get('lines') or []:
                ln_cents = extract_cents_from_record(ln)
                if ln_cents is not None:
                    cents += ln_cents
            if cents == 0:
                return None
        return cents

    # Helper: reply and set ticket status
    async def reply_and_solve(ticket_id: str, text: str, idempotency_key: str) -> None:
        if 'helpdesk_reply' in tool_schemas:
            await call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key
            })
        if 'helpdesk_set_status' in tool_schemas:
            await call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': idempotency_key + '-status'
            })

    # Handle approval.decided event
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if approved:
            # Determine payment tool and call
            order_id = pending.get('order_id')
            line_id = pending.get('line_id')
            action_type = pending.get('action_type')
            amount_cents = pending.get('amount_cents')
            customer = pending.get('customer')
            # Use payments_refund or payments_issue_credit depending on action_type
            if action_type in ('refund', 'missing_item_refund'):
                if 'payments_refund' in tool_schemas:
                    res = await call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': f'Approved refund for approval {aid}',
                        'idempotency_key': f'exec-appr:{aid}'
                    })
                    ctx.state.mark_approval_executed(aid, {'result': res})
                    return {'status': 'handled', 'summary': f'Refund executed for approval {aid}'}
            elif action_type in ('credit', 'spoiled_item_credit'):
                if 'payments_issue_credit' in tool_schemas:
                    res = await call_tool('payments_issue_credit', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': f'Approved credit for approval {aid}',
                        'idempotency_key': f'exec-appr:{aid}'
                    })
                    ctx.state.mark_approval_executed(aid, {'result': res})
                    return {'status': 'handled', 'summary': f'Credit executed for approval {aid}'}
            else:
                # Unknown action type, mark executed anyway
                ctx.state.mark_approval_executed(aid, {'result': 'no action'})
                return {'status': 'handled', 'summary': f'No payment action for approval {aid}'}
        else:
            ctx.state.mark_approval_executed(aid, {'result': 'not approved'})
            return {'status': 'handled', 'summary': f'Approval {aid} not approved'}

    # Handle ticket.created and other handled_event_kinds
    handled_kinds = [k.get('kind') for k in mold.get('handled_event_kinds', [])]
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id'}

        # Fetch ticket
        ticket = None
        if 'helpdesk_get_ticket' in tool_schemas:
            ticket = await call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        if not ticket:
            return {'status': 'rejected', 'summary': 'Ticket not found'}

        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate
            if 'helpdesk_set_status' in tool_schemas:
                await call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

        # Extract intent
        intent = await ctx.extract_facts(text=text, instruction='Classify intent for customer request', run_id=mold.get('run_id', ''), order_id=order_id)
        intent_type = intent.get('intent') or extract_intent(text)

        # Get order info
        order = None
        if order_id:
            order = await get_order(order_id)

        # Compute amount cents
        amount_cents = None
        if order:
            amount_cents = get_order_cents(order)

        # Handle intents
        # Skip, pause, cancel, swap -> subscription actions
        if intent_type in ('skip', 'pause', 'cancel', 'swap'):
            subscription_id = get_subscription_id(ticket, order, order_id, customer)
            if not subscription_id:
                # fallback: try orders_get_subscription if order_id
                if order_id and 'orders_get_subscription' in tool_schemas:
                    try:
                        sub_res = await call_tool('orders_get_subscription', {'subscription_id': order_id})
                        subscription_id = sub_res.get('subscription_id')
                    except Exception:
                        subscription_id = None
            if not subscription_id:
                # Cannot proceed without subscription_id
                return {'status': 'rejected', 'summary': 'Missing subscription_id for subscription action'}

            # Check cutoff times for skip, pause, swap
            # Fetch cutoff times
            cutoff_times = {}
            if 'kitchen_get_cutoffs' in tool_schemas:
                cutoff_times = await call_tool('kitchen_get_cutoffs', {})

            # Determine if before cutoff - simplified: assume always allowed for demo
            # TODO: implement cutoff logic with virtual_now and cutoff_times

            # Call subscription tool
            sub_tool_map = {
                'skip': 'subscription_skip',
                'pause': 'subscription_pause',
                'cancel': 'subscription_cancel',
                'swap': 'subscription_swap'
            }
            sub_tool = sub_tool_map.get(intent_type)
            if sub_tool not in tool_schemas:
                return {'status': 'rejected', 'summary': f'Tool {sub_tool} not available'}

            idempotency_key = f'{sub_tool}:{ticket_id}:{virtual_now}'
            args = {'subscription_id': subscription_id, 'idempotency_key': idempotency_key}
            # pause requires until_week, swap may require details - omitted for brevity
            if intent_type == 'pause':
                # For demo, pause until next week (not implemented)
                args['until_week'] = 'next_week_placeholder'

            await call_tool(sub_tool, args)

            # Reply and solve
            await reply_and_solve(ticket_id, f'{intent_type.capitalize()} processed for subscription {subscription_id}', idempotency_key)
            return {'status': 'handled', 'summary': f'{intent_type.capitalize()} action executed for subscription {subscription_id} on ticket {ticket_id}'}

        # Address change
        if intent_type == 'address':
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for address change'}
            if 'orders_update_address' not in tool_schemas:
                return {'status': 'rejected', 'summary': 'Tool orders_update_address not available'}
            new_address = ticket.get('new_address') or ticket.get('address') or ''
            if not new_address:
                return {'status': 'rejected', 'summary': 'Missing new address in ticket'}
            idempotency_key = f'orders_update_address:{ticket_id}:{virtual_now}'
            await call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key
            })
            await reply_and_solve(ticket_id, f'Address updated for order {order_id}', idempotency_key)
            return {'status': 'handled', 'summary': f'Address change executed for order {order_id} on ticket {ticket_id}'}

        # Refund or credit (complaints, missing, spoiled)
        if intent_type in ('refund', 'complaint'):
            # Determine if refund or credit
            # Check if photo evidence for spoiled
            photo_present = False
            if 'photo' in ticket and ticket['photo']:
                photo_present = True

            # Determine amount
            if amount_cents is None:
                # fallback to 0 or reject
                return {'status': 'rejected', 'summary': 'Cannot determine amount for refund/credit'}

            # Check prompt injection on reason text
            reason_text = text
            if contains_prompt_injection(reason_text):
                if 'helpdesk_set_status' in tool_schemas:
                    await call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                    })
                return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

            # Check approval gates
            approval_res = await check_approval_gates(amount_cents, 'refund', order_id, None, customer)
            if approval_res:
                return approval_res

            # If spoiled without photo, escalate to request photo
            if intent_type == 'refund' and not photo_present:
                # Escalate to request photo
                if 'helpdesk_reply' in tool_schemas:
                    await call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Please provide photo evidence to process your refund or credit.',
                        'idempotency_key': f'request-photo:{ticket_id}:{virtual_now}'
                    })
                if 'helpdesk_set_status' in tool_schemas:
                    await call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'set-pending-photo:{ticket_id}:{virtual_now}'
                    })
                return {'status': 'deferred', 'summary': 'Photo requested for spoiled item, no money moved'}

            # Process refund or credit
            if intent_type == 'refund':
                # Refund to card
                if 'payments_refund' not in tool_schemas:
                    return {'status': 'rejected', 'summary': 'Tool payments_refund not available'}
                idempotency_key = f'payments_refund:{ticket_id}:{virtual_now}'
                await call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Refund for ticket {ticket_id}',
                    'idempotency_key': idempotency_key
                })
                await reply_and_solve(ticket_id, f'Refund issued for {amount_cents} cents', idempotency_key)
                return {'status': 'handled', 'summary': f'Refund issued for ticket {ticket_id} amount {amount_cents} cents'}

            # Credit for spoiled with photo
            if intent_type == 'complaint' or (intent_type == 'refund' and photo_present):
                if 'payments_issue_credit' not in tool_schemas:
                    return {'status': 'rejected', 'summary': 'Tool payments_issue_credit not available'}
                idempotency_key = f'payments_issue_credit:{ticket_id}:{virtual_now}'
                await call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Store credit for ticket {ticket_id}',
                    'idempotency_key': idempotency_key
                })
                await reply_and_solve(ticket_id, f'Store credit issued for {amount_cents} cents', idempotency_key)
                return {'status': 'handled', 'summary': f'Store credit issued for ticket {ticket_id} amount {amount_cents} cents'}

        # Unknown or unhandled intent
        # Just mark handled
        if 'helpdesk_set_status' in tool_schemas:
            await call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'open',
                'idempotency_key': f'set-open:{ticket_id}:{virtual_now}'
            })
        return {'status': 'handled', 'summary': f'No specific action for intent {intent_type} on ticket {ticket_id}'}

    # Handle system.cutoff_time_reached
    if kind == 'system.cutoff_time_reached':
        # For demo, just acknowledge
        return {'status': 'handled', 'summary': 'Cutoff time reached event processed'}

    # Handle error.503_temporary
    if kind == 'error.503_temporary':
        # For demo, just defer for retry
        return {'status': 'deferred', 'summary': 'Temporary error, retry later'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} handled with no action'}
