# This file is part of Tryton.  The COPYRIGHT file at the top level of
# this repository contains the full copyright notices and license terms.
from collections import defaultdict
from decimal import Decimal

from sql import Literal, Null
from sql.aggregate import Max, Sum
from sql.conditionals import Case, Coalesce
from sql.operators import Concat

from trytond.modules.sale_credit_limit.party import Party as SaleCreditParty
from trytond.pool import Pool, PoolMeta
from trytond.transaction import Transaction


class Party(metaclass=PoolMeta):
    __name__ = 'party.party'

    @classmethod
    def _credit_limit_candidate_lines(cls, parties, company):
        """Return lines which may still contribute to the credit amount."""
        pool = Pool()
        Invoice = pool.get('account.invoice')
        InvoiceLine = pool.get('account.invoice.line')
        Sale = pool.get('sale.sale')
        Line = pool.get('sale.line')

        invoice = Invoice.__table__()
        invoice_line = InvoiceLine.__table__()
        sale = Sale.__table__()
        line = Line.__table__()

        posted = invoice.move != Null
        compatible_unit = (
            (line.unit == Null)
            | (invoice_line.unit == Null)
            | (invoice_line.unit == line.unit))
        invoiced_quantity = Sum(Case(
                (posted & compatible_unit, invoice_line.quantity),
                else_=Literal(0)))
        different_unit = Max(Case(
                (posted & ~compatible_unit, Literal(1)),
                else_=Literal(0)))

        query = (
            sale
            .join(line, condition=line.sale == sale.id)
            .join(invoice_line, 'LEFT', condition=(
                        (invoice_line.origin == Concat('sale.line,', line.id))
                        & (invoice_line.type == 'line')))
            .join(invoice, 'LEFT', condition=invoice.id == invoice_line.invoice)
            .select(
                line.id,
                line.sale,
                where=(
                    (sale.company == company)
                    & sale.party.in_([party.id for party in parties])
                    & sale.state.in_(['confirmed', 'processing'])
                    & (line.type == 'line')
                    & (line.quantity > 0)),
                group_by=[line.id, line.sale, line.quantity, line.unit],
                having=(
                    (different_unit > 0)
                    | (line.quantity > Coalesce(
                            invoiced_quantity, Literal(0))))))
        cursor = Transaction().connection.cursor()
        cursor.execute(*query)
        return list(cursor)

    @classmethod
    def get_credit_amount(cls, parties, name):
        pool = Pool()
        Currency = pool.get('currency.currency')
        InvoiceLine = pool.get('account.invoice.line')
        Sale = pool.get('sale.sale')
        SaleIgnoredInvoice = pool.get(
            'sale.sale-ignored-account.invoice')
        Line = pool.get('sale.line')
        LineIgnoredMove = pool.get('sale.line-ignored-stock.move')
        LineTax = pool.get('sale.line-account.tax')
        Uom = pool.get('product.uom')
        User = pool.get('res.user')

        # Replace sale_credit_limit's calculation to compute the pending sale
        # amount and its taxes from the same set of records.
        amounts = super(SaleCreditParty, cls).get_credit_amount(parties, name)

        user = User(Transaction().user)
        if not user.company:
            return super(Party, cls).get_credit_amount(parties, name)
        currency = user.company.currency
        company_id = Transaction().context.get('company')
        parties = {party.id: party for party in parties}

        candidates = cls._credit_limit_candidate_lines(
            list(parties.values()), company_id)
        if not candidates:
            return amounts
        line_ids, sale_ids = zip(*candidates)
        lines = Line.browse(line_ids)
        sales = sorted(
            Sale.browse(set(sale_ids)),
            key=lambda sale: (sale.party.id, sale.id))
        lines_by_sale = defaultdict(list)
        for line in lines:
            lines_by_sale[line.sale.id].append(line)

        invoice_lines_by_line = defaultdict(list)
        invoice_lines = InvoiceLine.search([
                ('origin', 'in', lines),
                ])
        for invoice_line in invoice_lines:
            if isinstance(invoice_line.origin, Line):
                invoice_lines_by_line[invoice_line.origin.id].append(
                    invoice_line)

        ignored_invoices_by_sale = defaultdict(set)
        ignored_invoice_relations = SaleIgnoredInvoice.search([
                ('sale', 'in', sales),
                ])
        for relation in ignored_invoice_relations:
            ignored_invoices_by_sale[relation.sale.id].add(
                relation.invoice.id)

        ignored_moves_by_line = defaultdict(list)
        ignored_move_relations = LineIgnoredMove.search([
                ('sale_line', 'in', lines),
                ])
        for relation in ignored_move_relations:
            ignored_moves_by_line[relation.sale_line.id].append(
                relation.move)

        taxes_by_line = defaultdict(list)
        tax_relations = LineTax.search([
                ('line', 'in', lines),
                ])
        for relation in tax_relations:
            taxes_by_line[relation.line.id].append(relation.tax)

        tax_amounts = []
        for sale in sales:
            party = parties[sale.party.id]
            amount = Decimal()
            tax_amount = Decimal()
            ignored_invoices = ignored_invoices_by_sale[sale.id]
            for line in lines_by_sale[sale.id]:
                quantity = line.quantity
                if sale.invoice_method == 'fulfillment':
                    for move in ignored_moves_by_line[line.id]:
                        quantity -= Uom.compute_qty(
                            move.unit, move.quantity, line.unit, round=False)
                for invoice_line in invoice_lines_by_line[line.id]:
                    invoice = invoice_line.invoice
                    invoice_unit = invoice_line.unit or line.unit
                    if invoice and invoice.id in ignored_invoices:
                        if line.unit:
                            quantity -= Uom.compute_qty(
                                invoice_unit, invoice_line.quantity,
                                line.unit, round=False)
                        else:
                            quantity -= invoice_line.quantity
                    if (invoice_line.type == 'line'
                            and invoice and invoice.move):
                        if line.unit:
                            quantity -= Uom.compute_qty(
                                invoice_unit, invoice_line.quantity,
                                line.unit, round=False)
                        else:
                            quantity -= invoice_line.quantity

                if quantity <= 0:
                    continue

                line_amount = Decimal(str(quantity)) * line.unit_price
                amount += Currency.compute(
                    sale.currency, line_amount, party.currency,
                    round=False)
                if sale.sale_credit_limit_amount == 'total_amount':
                    line_amount = Currency.compute(
                        sale.currency, line_amount, currency, round=False)
                    for tax in taxes_by_line[line.id]:
                        if tax.rate:
                            tax_amount += line_amount * tax.rate

            amounts[party.id] = party.currency.round(
                amounts[party.id] + amount)
            tax_amounts.append((party.id, tax_amount))

        # Keep taxes as a separate addition to preserve the rounding order of
        # the previous sale_credit_limit and sale_credit_limit_total passes.
        for party_id, tax_amount in tax_amounts:
            amounts[party_id] = currency.round(
                amounts[party_id] + tax_amount)
        return amounts
