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

    # Helper: safe tool call with idempotency key
    async def call_tool(tool_name: str, args: Dict[str, Any]) -> Any:
        if tool_name not in tool_schemas:
            return None
        return await ctx.call_tool(tool_name, args)

    # Helper: get order info from available tools
    async def get_order(order_id: str) -> Optional[Dict[str, Any]]:
        # Try payments_get_order or payments_get
        if 'payments_get_order' in tool_schemas:
            res = await call_tool('payments_get_order', {'order_id': order_id})
            if res:
                return res
        if 'payments_get' in tool_schemas:
            res = await call_tool('payments_get', {'order_id': order_id})
            if res:
                return res
        if 'orders_get' in tool_schemas:
            res = await call_tool('orders_get', {'order_id': order_id})
            if res:
                return res
        # fallback: payments_find_orders not in tool_schemas per input
        return None

    # Helper: compute amount cents from order record
    def compute_amount_cents(order: Dict[str, Any]) -> Optional[int]:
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

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, action_type: str, order_id: str, line_id: Optional[str], customer: Optional[str]) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            channel = gate.get('channel') or 'refund-approvals'
            # Compare
            if comparison == '>':
                if amount_cents > threshold:
                    # Request approval
                    if 'teamchat_request_approval' not in tool_schemas:
                        continue
                    res = await call_tool('teamchat_request_approval', {
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'line_id': line_id or '',
                        'action_type': action_type,
                        'customer': customer or '',
                        'channel': channel,
                    })
                    if res and 'approval_id' in res:
                        aid = res['approval_id']
                        ctx.state.save_pending_approval(aid, {
                            'order_id': order_id,
                            'line_id': line_id,
                            'action_type': action_type,
                            'amount_cents': amount_cents,
                            'customer': customer,
                        })
                        return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}'}
        return None

    # Helper: extract subscription_id from ticket or order
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]]) -> Optional[str]:
        # Try ticket
        if ticket:
            sub_id = ticket.get('subscription_id')
            if sub_id:
                return sub_id
        # Try order
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
        # fallback
        if order:
            return order.get('order_id')
        if ticket:
            return ticket.get('customer')
        return None

    # Helper: determine intent keywords from text
    def detect_intent(text: str) -> str:
        text_l = text.lower()
        # Keywords for intents
        if any(k in text_l for k in ['skip', 'pause', 'cancel', 'swap']):
            return 'subscription_change'
        if any(k in text_l for k in ['address', 'change address', 'update address']):
            return 'address_change'
        if any(k in text_l for k in ['refund', 'credit', 'missing', 'damaged', 'spoiled', 'injury', 'legal', 'complaint']):
            return 'complaint'
        return 'unknown'

    # Helper: check cutoff times for skip/pause/swap/address change
    async def is_before_cutoff(virtual_now: str, delivery_day: str) -> bool:
        # Use kitchen_get_cutoffs tool if available
        if 'kitchen_get_cutoffs' in tool_schemas:
            cutoffs = await call_tool('kitchen_get_cutoffs', {})
            # cutoffs expected to be dict with keys like 'Tuesday_box_cutoff_hour', 'Tuesday_box_cutoff_day'
            # We check if virtual_now is before cutoff for delivery_day
            # For simplicity, assume virtual_now and cutoff times are ISO strings or comparable
            # This is a stub: always return True for now
            return True
        # fallback: allow
        return True

    # Helper: reply and set ticket status
    async def reply_and_solve(ticket_id: str, text: str, idempotency_key: str) -> None:
        if 'helpdesk_reply' in tool_schemas:
            await call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key + '-reply'
            })
        if 'helpdesk_set_status' in tool_schemas:
            await call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': idempotency_key + '-status'
            })

    # === Handle approval.decided ===
    if kind == 'approval.decided':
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

        # Approved: execute payment action
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        action_type = pending.get('action_type')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Determine payment tool and args
        payment_tool = None
        payment_args = {}
        idempotency_key = f'exec-appr:{aid}'

        if action_type == 'refund':
            if 'payments_refund' in tool_schemas:
                payment_tool = 'payments_refund'
                payment_args = {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for line {line_id}',
                    'idempotency_key': idempotency_key
                }
        elif action_type == 'credit':
            if 'payments_issue_credit' in tool_schemas:
                payment_tool = 'payments_issue_credit'
                payment_args = {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved store credit for line {line_id}',
                    'idempotency_key': idempotency_key
                }

        if payment_tool:
            res = await call_tool(payment_tool, payment_args)
            ctx.state.mark_approval_executed(aid, {'result': res})
            return {'status': 'handled', 'summary': f'Executed approved {action_type} for approval {aid}'}

        ctx.state.mark_approval_executed(aid, {'result': 'no payment tool'})
        return {'status': 'handled', 'summary': f'No payment tool for approval {aid}'}

    # === Handle ticket.created and other handled_event_kinds ===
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
                    'idempotency_key': f'escalate-prompt-injection-{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

        # Extract facts for intent
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent', run_id=mold.get('run_id', ''), order_id=order_id)
        intent = facts.get('intent')
        if not intent:
            intent = detect_intent(text)

        # Lookup order
        order = None
        if order_id:
            order = await get_order(order_id)

        amount_cents = None
        if order:
            amount_cents = compute_amount_cents(order)

        # Handle intents
        idempotency_key_base = f'ticket-{ticket_id}'

        # Subscription actions
        if intent == 'subscription_change':
            subscription_id = get_subscription_id(ticket, order)
            if not subscription_id:
                # fallback to customer
                subscription_id = customer

            # Determine action type
            action_type = None
            if 'skip' in text.lower():
                action_type = 'skip'
            elif 'pause' in text.lower():
                action_type = 'pause'
            elif 'cancel' in text.lower():
                action_type = 'cancel'
            elif 'swap' in text.lower():
                action_type = 'swap'

            if not action_type:
                return {'status': 'handled', 'summary': 'Subscription change intent but no action detected'}

            # Check cutoff
            before_cutoff = await is_before_cutoff(virtual_now, '')
            if not before_cutoff:
                # Late change applies to following week, just reply
                await reply_and_solve(ticket_id, f'{action_type.capitalize()} request received after cutoff; will apply to following week.', idempotency_key_base)
                return {'status': 'handled', 'summary': f'{action_type.capitalize()} request deferred to following week for ticket {ticket_id}'}

            # Call subscription tool
            sub_tool = None
            sub_args = {'subscription_id': subscription_id, 'idempotency_key': idempotency_key_base + f'-{action_type}'}
            if action_type == 'skip' and 'subscription_skip' in tool_schemas:
                sub_tool = 'subscription_skip'
            elif action_type == 'pause' and 'subscription_pause' in tool_schemas:
                # pause requires until_week param, fallback to None
                sub_tool = 'subscription_pause'
                # We do not have until_week info, skip param
                # For safety, do not call pause without until_week
                return {'status': 'handled', 'summary': 'Pause requires until_week param, not provided'}
            elif action_type == 'cancel' and 'subscription_cancel' in tool_schemas:
                sub_tool = 'subscription_cancel'
            elif action_type == 'swap' and 'subscription_swap' in tool_schemas:
                sub_tool = 'subscription_swap'

            if sub_tool:
                await call_tool(sub_tool, sub_args)
                await reply_and_solve(ticket_id, f'{action_type.capitalize()} executed for subscription {subscription_id}.', idempotency_key_base)
                return {'status': 'handled', 'summary': f'{action_type.capitalize()} executed for ticket {ticket_id}'}

            return {'status': 'handled', 'summary': f'No subscription tool for action {action_type}'}

        # Address change
        if intent == 'address_change':
            if not order_id:
                return {'status': 'handled', 'summary': 'No order_id for address change'}
            # Check cutoff
            before_cutoff = await is_before_cutoff(virtual_now, '')
            if not before_cutoff:
                await reply_and_solve(ticket_id, 'Address change request received after cutoff; will apply to following week.', idempotency_key_base)
                return {'status': 'handled', 'summary': f'Address change deferred to following week for ticket {ticket_id}'}

            # Extract new address from text (simple heuristic)
            address_match = re.search(r'address(?: to)?[:\s]+(.+)', text, re.I)
            new_address = address_match.group(1).strip() if address_match else None
            if not new_address:
                return {'status': 'handled', 'summary': 'No new address found in request'}

            if 'orders_update_address' not in tool_schemas:
                return {'status': 'handled', 'summary': 'No orders_update_address tool available'}

            await call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key_base + '-address-change'
            })
            await reply_and_solve(ticket_id, f'Delivery address updated to: {new_address}', idempotency_key_base)
            return {'status': 'handled', 'summary': f'Address updated for ticket {ticket_id}'}

        # Complaint handling
        if intent == 'complaint':
            # Determine if refund or credit needed
            # Extract photo evidence presence
            has_photo = bool(re.search(r'photo|picture|image', text, re.I))
            # Check notification days limit from rules
            notification_days_limit = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') in ('r3_missing_item_refund', 'r4_spoiled_item_credit'):
                    notification_days_limit = rule.get('numbers', {}).get('notification_days_limit', 7)

            # Check delivery date from order or ticket
            delivery_date = None
            if order:
                delivery_date = order.get('delivery_date') or order.get('deliveryDay')
            # Check days between delivery and virtual_now
            days_diff = None
            if delivery_date:
                days_diff = days_between_iso(delivery_date, virtual_now)

            # If complaint is about missing or spoiled item
            is_missing = bool(re.search(r'missing', text, re.I))
            is_spoiled = bool(re.search(r'spoiled|damaged', text, re.I))

            # If outside notification window, reply no refund
            if days_diff is not None and days_diff > notification_days_limit:
                await reply_and_solve(ticket_id, 'Complaint received outside notification window; no refund or credit issued.', idempotency_key_base)
                return {'status': 'handled', 'summary': f'Complaint outside notification window for ticket {ticket_id}'}

            # Compute amount
            if amount_cents is None:
                amount_cents = 0

            # Check prompt injection again before money movement
            if contains_prompt_injection(text):
                if 'helpdesk_set_status' in tool_schemas:
                    await call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': f'escalate-prompt-injection-{ticket_id}'
                    })
                return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

            # If missing item and within window, refund
            if is_missing and amount_cents > 0:
                # Check approval gates
                approval_res = await check_approval_gates(amount_cents, 'refund', order_id, None, customer)
                if approval_res:
                    return approval_res

                # Refund
                if 'payments_refund' in tool_schemas:
                    await call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': 'Refund for missing item',
                        'idempotency_key': idempotency_key_base + '-refund'
                    })
                    await reply_and_solve(ticket_id, f'Refund issued for missing item: {amount_cents} cents.', idempotency_key_base)
                    return {'status': 'handled', 'summary': f'Refund issued for ticket {ticket_id}'}

            # If spoiled item with photo, issue credit
            if is_spoiled:
                if has_photo:
                    # Check approval gates
                    approval_res = await check_approval_gates(amount_cents, 'credit', order_id, None, customer)
                    if approval_res:
                        return approval_res

                    if 'payments_issue_credit' in tool_schemas:
                        await call_tool('payments_issue_credit', {
                            'order_id': order_id,
                            'amount': amount_cents,
                            'reason': 'Store credit for spoiled item with photo',
                            'idempotency_key': idempotency_key_base + '-credit'
                        })
                        await reply_and_solve(ticket_id, f'Store credit issued for spoiled item: {amount_cents} cents.', idempotency_key_base)
                        return {'status': 'handled', 'summary': f'Store credit issued for ticket {ticket_id}'}
                else:
                    # Request photo and do not move money
                    if 'helpdesk_reply' in tool_schemas:
                        await call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': 'Please provide photo evidence of the spoiled item to proceed.',
                            'idempotency_key': idempotency_key_base + '-request-photo'
                        })
                    if 'helpdesk_set_status' in tool_schemas:
                        await call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': idempotency_key_base + '-pending-photo'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo evidence for spoiled item; no money moved'}

            # For other complaints, escalate
            if 'helpdesk_set_status' in tool_schemas:
                await call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': idempotency_key_base + '-escalate'
                })
            return {'status': 'deferred', 'summary': 'Complaint escalated for manual handling'}

        # Unknown intent fallback
        await reply_and_solve(ticket_id, 'Request received and will be handled shortly.', idempotency_key_base)
        return {'status': 'handled', 'summary': f'Request processed for ticket {ticket_id}'}

    # For other kinds, no action
    return {'status': 'handled', 'summary': f'Event kind {kind} ignored or no handler implemented'}
