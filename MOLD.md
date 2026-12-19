# Product Mold: Larkspur Pantry (prod-e0dd378c)
- **Version:** `1.0.0`
- **Run ID:** `01a28f67-3883-7064-ba59-8cb7cdc6085b`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-order-1.jsonl`

## Goal
Handle customer tickets for skipping, pausing, canceling, changing addresses, swapping meals, and complaints end to end, ensuring kitchen and accounts are updated correctly and customers are sorted the same day.

## Escalation Rules (Human Handoff)
- **e1_refund_or_credit_required**: Refund or store credit requested or needed (Source: `persona:aoife` — Aoife states refunds and store credit increases require human handling)
- **e2_missing_photo_for_spoiled_item**: Spoiled item reported without photo after request for photo (Source: `persona:aoife` — No money moved without photo; escalation needed to request photo)

## Rules
- **r1_skip_pause_change_cutoff — Cutoff times for skipping, pausing, or changing box**: Request to skip, pause, or change box received -> Allow change only if received before packing cutoff time for the delivery day; otherwise apply change to following week
  - Numbers: `{"Tuesday_box_cutoff_hour": 18, "Tuesday_box_cutoff_day": "Sunday", "Thursday_box_cutoff_hour": 18, "Thursday_box_cutoff_day": "Tuesday", "Saturday_box_cutoff_hour": 18, "Saturday_box_cutoff_day": "Thursday"}` | Source: `persona:declan`
  - Reason: Explicit cutoff times provided by Declan overriding outdated 48-hour rule
- **r2_allergen_handling — Allergen exclusion in packing**: Customer has declared allergens in account -> Never pack a meal containing any of the customer's allergens
  - Numbers: `{}` | Source: `policy:allergens`
  - Reason: Policy explicitly states allergen exclusion
- **r3_missing_item_refund — Refund for missing items**: Customer reports missing item within 7 days of delivery -> Refund missing item price to customer's card
  - Numbers: `{"notification_days_limit": 7}` | Source: `policy:changes, persona:aoife`
  - Reason: Policy states 7-day contact window and Aoife confirms refund to card at meal price
- **r4_spoiled_item_credit — Store credit for spoiled items with photo**: Customer reports spoiled item with photo evidence within 7 days -> Issue store credit for meal price; if no photo, request photo and do not move money
  - Numbers: `{"notification_days_limit": 7}` | Source: `persona:aoife`
  - Reason: Aoife specifies store credit only with photo; no money moved without photo
- **r5_address_change — Address change handling** `[DEFAULT]`: Customer requests address change before packing cutoff -> Update delivery address for upcoming delivery
  - Numbers: `{}` | Source: `request_text, persona:declan`
  - Reason: Address changes are common and must be handled before packing cutoff; no explicit policy but inferred from request and Declan's cutoff info
- **r6_meal_swap_cutoff — Meal swap cutoff times**: Customer requests meal swap -> Allow swap only if before packing cutoff time for delivery day; otherwise apply to following week
  - Numbers: `{"Tuesday_box_cutoff_hour": 18, "Tuesday_box_cutoff_day": "Sunday", "Thursday_box_cutoff_hour": 18, "Thursday_box_cutoff_day": "Tuesday", "Saturday_box_cutoff_hour": 18, "Saturday_box_cutoff_day": "Thursday"}` | Source: `persona:declan`
  - Reason: Declan confirms packing cutoff times apply to swaps
- **r7_complaint_handling — Complaint ticket handling** `[DEFAULT]`: Customer complaint received -> Process complaint ticket end to end, escalate if refund or credit needed
  - Numbers: `{}` | Source: `request_text, persona:aoife`
  - Reason: Complaints are common and must be handled fully; refunds and credits trigger escalation

## Approval Gates
- Channel `teamchat`, threshold `0` cents (`>`) — Source: `request_text`

## Handled Event Kinds
- `ticket.created`: Process customer requests for skip, pause, cancel, address change, meal swap, or complaints (Source: `request_text`)
- `approval.decided`: Handle approval decisions for refunds or credits (Source: `request_text`)
- `system.cutoff_time_reached`: Lock changes for delivery week and apply late changes to following week (Source: `persona:declan`)
- `error.503_temporary`: Retry processing after temporary errors (Source: `persona:aoife`)
