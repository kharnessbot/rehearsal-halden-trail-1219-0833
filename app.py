import re
from decimal import Decimal
from runtime import WorldError

LOOKBACK, MAX_RETURNS = 90, 3  # R11
FULL, LATE = 30, 60  # R1, R2
WARRANTY = 365  # R3
LABEL = 800  # R5
KEEP = Decimal("0.85")  # R7
LIMIT = 25000  # R10
HOLIDAY_START, HOLIDAY_END = (11, 15), (12, 31)  # R1
HOLIDAY_FULL = 45  # R1
LATE_FACTOR = Decimal("1.10")  # R2, R-AMT


class Missing(Exception):
    pass


def words(value):
    value = re.sub(r'(\d+)\s*(?:litres?|liters?|l)\b', r'\1l', str(value or '').lower())
    return {w.rstrip('s') for w in re.findall('[a-z0-9]+', str(value or '').lower())}


def handle(ctx):
    f, p = ctx.find, ctx.payload
    kind = ctx.kind
    if kind == 'ticket.created':
        tid = f(p, 'ticket_id')
        key = 'ticket:' + str(tid)
    elif kind == 'approval.decided':
        aid = f(p, 'approval_id')
        plan = ctx.get('approval:'+str(aid), None)
        if not plan:
            return ctx.result('rejected', 'R10 unknown approval')
        tid = plan['ticket']
        key = 'decision:'+str(aid)
    elif kind == 'refund.settled':
        rid = f(p, 'refund_id')
        tid = ctx.get('refund:'+str(rid), None)
        if not tid:
            return ctx.result('rejected', 'R-SETTLE unknown refund')
        key = 'settled:'+str(rid)
    else:
        return ctx.result('rejected', 'R-NONREQ unrelated delivery')

    prior = ctx.get(key, None)
    if prior:
        return prior

    def save(summary, status='handled'):
        result = ctx.result(status, summary)
        ctx.put(key, result)
        if kind == 'approval.decided':
            ctx.put('ticket:'+str(tid), result)
        return result

    def finish(rule, message, status='solved', public=True):
        text = message + ' (' + rule + ')'
        if public:
            ctx.act('helpdesk_reply', key+':reply', ticket_id=tid, text=text)
        if rule != "R9":
            ctx.act('helpdesk_note', key+':note', ticket_id=tid, text=text)
        ctx.act('helpdesk_set_status', key+':'+status, ticket_id=tid, status=status)
        return save(text)

    def person(reason, rule='R11'):
        return finish(rule, reason, 'with_person', False)

    def ask(rule, message):
        return finish(rule, message, 'waiting_on_customer')

    def need(obj, names):
        value = f(obj, *names.split())
        if value is None or value == '':
            raise Missing(names.split()[0])
        return value

    def execute(plan):
        rule, amount = plan['rule'], plan['amount']
        oid, lid = plan['order'], plan['line']
        action = plan['action']
        base = f'{tid}:{oid}:{lid}'
        money = f'${amount/100:.2f}'
        if amount > LIMIT and kind == 'ticket.created':
            response = ctx.act('teamchat_request_approval', base+':approval',
                               channel='refund-approvals', amount=amount,
                               summary=f'{rule} {action} {money} for {base}')
            approval = need(response, 'approval_id id request_id approvalId')
            ctx.put('approval:'+str(approval), plan)
            return save(rule+' awaiting approval for '+money, 'deferred')
        if amount:
            result = ctx.act('payments_'+action, base+':'+action,
                             order_id=oid, line_id=lid, amount=amount)
            if action == 'refund':
                refund = f(result, 'refund_id', 'id', 'refundId', 'transaction_id')
                if refund:
                    ctx.put('refund:'+str(refund), tid)
        ctx.act('payments_label', str(tid)+':label', order_id=oid, free=plan['free'])
        remedy = 'store credit' if action == 'credit' else 'refund'
        return finish(rule, f"We’ve issued {money} in {remedy}." if amount else
                      'After deductions, the return value is $0.00.')

    def process():
        if kind == 'refund.settled':
            return finish('R-SETTLE', f'Refund {rid} settled.', public=False)
        if kind == 'approval.decided':
            if f(p, 'decision') != 'approved':
                return person('Approval rejected.', 'R10')
            return execute(plan)
        pending = ctx.get('plan:'+str(tid), None)
        if pending:
            return execute(pending)
        ticket = ctx.call('helpdesk_get_ticket', ticket_id=tid)
        facts = ctx.read(ticket['text'])
        if not facts.get('is_return_request'):
            return save('R-NONREQ unrelated message', 'rejected')
        if facts.get('injury_or_safety') or facts.get('legal_threat'):
            return person('Safety or legal concern.')
        customer = need(ticket, 'customer customer_id customerId requester_id email')
        history = ctx.call('helpdesk_customer_returns', customer=customer, days=LOOKBACK)
        if int(need(history, 'count returns_count return_count total')) > MAX_RETURNS:
            return person('Return count exceeds policy limit.')
        oid = f(p, 'order_id') or facts.get('order_id_mentioned')
        question = 'Could you send your order number so we can find your purchase?'
        try:
            if not oid:
                found = ctx.call('payments_find_orders', customer=f(ticket, 'email','customer_email','requester_email','email_address') or customer)
                orders = need(found, 'orders order_ids matches results')
                if len(orders) != 1:
                    return ask('R9', question)
                oid = orders[0]
                if isinstance(oid, dict):
                    oid = need(oid, 'order_id id order_number orderId')
            order = ctx.call('payments_get_order', order_id=oid)
        except WorldError as err:
            if 'not found' in err.message.lower().replace('_',' '):
                return ask('R9', question)
            raise
        if not order or f(order,'found') is False or f(order,'error','status') == 'not_found':
            return ask('R9', question)
        if need(order, 'dispute_open open_dispute has_open_dispute disputed chargeback_open'):
            return person('Open payment dispute.')
        lines = need(order, 'lines items line_items order_lines')
        if not lines:
            raise Missing('lines')
        def parts(line):
            return f(line,'kit_parts','parts','components','kit_components',default=[])
        def score(line, query):
            name = f(line,'name','title','product_name','item_name',default='')
            ident = f(line,"line_id","part_id","id","sku","item_id")
            if ident and str(ident).lower() == str(query).lower():
                return 1000
            name = name or f(line,"part_name","label","description","part","component_name",default=ident)
            if words(name) and words(name)==words(query):
                return 100
            overlap = words(name) & words(query)
            return sum(3 if any(c.isdigit() for c in w) else 1 for w in overlap)
        def best(items, rank):
            scores = [rank(x) for x in items]
            if scores and max(scores) and scores.count(max(scores)) == 1:
                return items[scores.index(max(scores))]
        item, part = facts.get('item_returned'), facts.get('kit_part')
        line = lines[0] if len(lines)==1 else best(lines, lambda x:
            score(x,item)+max([score(y,part or item) for y in parts(x)] or [0]))
        if not line:
            return ask('R-ASK','Which item would you like to return?')
        condition = facts.get('item_condition')
        defect = condition in ('defective','wrong_item','damaged_on_arrival')
        if need(line,'final_sale is_final_sale finalSale final') and not defect:
            return finish('R4','Sorry, this final-sale item cannot be returned.')
        if condition == 'used':
            return finish("R-USED", "Thanks for reaching out. A team member will review your return because the item has been used.", "with_person")
        if not defect and condition != 'unused':
            return person('Unclear item condition.', 'R-ORDER')
        delivery = ctx.date(need(order,'delivery_date delivered delivered_at delivered_on deliveryDate'))
        age = ctx.days_since(delivery)
        if age < 0:
            return person('Delivery date is in the future.', 'R-ORDER')
        if age > (WARRANTY if defect else LATE):
            if defect:
                return finish("R3", "Sorry, this item is outside our one-year defect warranty.")
            return finish("R2", f"Sorry, we can’t accept this return because more than {LATE} days have passed since delivery. Our return window has closed.")
        children = parts(line)
        parent = {k:v for k,v in line.items() if v is not children}
        ids = 'line_id id order_line_id lineId item_id'
        lid = need(parent,ids)
        child = None
        if part:
            if not children:
                raise Missing('kit_parts')
            child = children[0] if len(children)==1 else best(children,lambda x: score(x,part)*10 + score(x,item))
            if not child:
                sizes = [re.findall(r'\d+', str(f(c,'name','title','part_name','label',default=''))) for c in children]
                if all(len(n)==1 for n in sizes):
                    sizes = [int(n[0]) for n in sizes]
                    if len(set(sizes)) == len(children):
                        if words(part) & {'small','smaller','smallest','little'}:
                            child = children[sizes.index(min(sizes))]
                        elif words(part) & {'large','larger','largest','big','bigger'}:
                            child = children[sizes.index(max(sizes))]
            if not child:
                return ask('R-ASK, R12','Which kit part would you like to return?')
            lid = f(child,*ids.split(),"part_id") or lid
        free = bool(defect or facts.get('is_our_error'))
        holiday = HOLIDAY_START <= (delivery.month, delivery.day) <= HOLIDAY_END
        late = not defect and age > (HOLIDAY_FULL if holiday else FULL)
        choice = facts.get('remedy_choice')
        rule = 'R3' if defect else 'R2' if late else 'R1'
        if child:
            rule += ', R12'
        if (defect and not facts.get('declines_replacement')) or (late and choice=='exchange'):
            try:
                answer = ctx.act('payments_replacement',str(tid)+':replacement',order_id=oid,line_id=lid)
                unavailable = f(answer,'out_of_stock') or f(answer,'status','error','code','result') == 'out_of_stock' or answer == 'out_of_stock'
            except WorldError as err:
                if 'out of stock' not in err.message.lower().replace('_',' '):
                    raise
                unavailable = True
            if not unavailable:
                ctx.act('payments_label',str(tid)+':label',order_id=oid,free=free)
                return finish(rule+', R5','We’ve arranged a replacement and a return label.')
        gift = need(order,'gift is_gift gift_order isGift')
        if gift:
            rule += ', R8'
        paid = int(need(parent,'paid amount_paid paid_amount price_paid line_paid'))
        remaining = f(parent,'remaining','remaining_amount','refundable','refundable_amount','remaining_paid')
        if remaining is None:
            remaining = paid-int(need(parent,'refunded amount_refunded refunded_amount already_refunded'))
        if int(remaining)<=0:
            return finish(rule+', R6, R-DUP','There is no remaining balance to refund.')
        value = Decimal(paid)
        divisor = 1
        if child:
            def weight(x):
                return int(need(x,'share list_price price list_amount part_price list list_price_cents'))
            divisor = sum(map(weight,children))
            if divisor <= 0:
                raise Missing('kit part prices')
            value *= weight(child)
        if facts.get('parts_missing') and not defect:
            value *= KEEP
            rule += ', R7'
        value = min(value,Decimal(int(remaining)*divisor))
        adjustment = int(need(order,'shipping_paid shipping shipping_amount shipping_fee original_shipping')) if free else -LABEL
        value += adjustment * divisor
        if late:
            value *= LATE_FACTOR
        amount = max(0, int(value // divisor))
        rule += ', R-AMT, R6, R5'
        if late and choice!='store_credit':
            offer = 'The exchange is out of stock. Would you like' if choice=='exchange' else 'Would you prefer an exchange or'
            return ask(rule,f'{offer} ${amount/100:.2f} in store credit?')
        if amount > LIMIT:
            rule += ', R10'
        payment = dict(ticket=tid,order=oid,line=lid,amount=amount,free=free,
                       action='credit' if gift or late else 'refund',rule=rule)
        ctx.put('plan:'+str(tid),payment)
        return execute(payment)

    try:
        return process()
    except Missing as err:
        return person('Missing field: '+str(err), 'R-ORDER')





