"""The Quillmont data model, complete enough to build its database: ontology.json (the entities, their fields and the business filters, as
the document benchmark uses them) plus what a data team would also write down: what each column means, the links between entities, the
columns the filters use, and which fields hold personal data. Everything is fictional.

    python3 evals/quillmont/model.py out.xlsx      writes it in the product's Excel format (upload it on the Model page, or import_model())
    from model import MODEL                        the model dict, as tests/fixtures/sample_model.py gives one
"""
import copy
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
BASE = json.loads((HERE / 'ontology.json').read_text())

# columns the business filters use, and a few a real system has, that ontology.json leaves out: (entity, column, type, business name, description, extra)
EXTRA = [
    ('customer', 'vat_number', 'text', 'VAT number', 'EU VAT number of the customer, when it has one. With an EU country it means reverse-charge invoicing.', {}),
    ('customer', 'channel', 'text', 'Sales channel', 'How the customer buys: directly from Quillmont or through a reseller partner.', {'allowed_values': ['direct', 'reseller'], 'role': 'dimension'}),
    ('customer', 'discount_code', 'text', 'Discount', 'The discount the customer is entitled to, if any.', {'role': 'foreign_key', 'references': 'Discount'}),
    ('customer', 'contact_email', 'text', 'Contact email', 'Email address of the main contact person at the customer.', {'sensitivity': 'personal', 'agent_access': 'masked'}),
    ('customer', 'created_at', 'timestamp', 'Customer since', 'When the customer signed up.', {}),
    ('plan_price', 'effective_to', 'date', 'Effective to', 'Last day this price applies; empty for the price in force now. A plan has one row per price change.', {}),
    ('subscription', 'start_date', 'date', 'Start date', 'First day of the subscription.', {}),
    ('subscription', 'end_date', 'date', 'End date', 'Last day of service; empty while the subscription runs.', {}),
    ('invoice', 'status', 'text', 'Invoice status', 'open: not paid yet; paid: settled in full; void: cancelled.', {'allowed_values': ['open', 'paid', 'void'], 'role': 'dimension'}),
    ('payment', 'status', 'text', 'Payment status', 'succeeded, failed (the card or debit was refused) or refunded.', {'allowed_values': ['succeeded', 'failed', 'refunded'], 'role': 'dimension'}),
    ('device', 'unlinked_at', 'timestamp', 'Unlinked at', 'When the device was removed from its vault; empty while linked.', {}),
    ('enrolment_code', 'expires_at', 'timestamp', 'Expires at', 'When the code stops working if unused.', {}),
    ('restore_point', 'on_legal_hold', 'boolean', 'On legal hold', 'True when a legal hold keeps the restore point past its expiry.', {}),
    ('support_ticket', 'escalated_to_complaints_officer', 'boolean', 'Escalated', 'True when a complaint was escalated to the complaints officer.', {}),
    ('support_ticket', 'closed_at', 'timestamp', 'Closed at', 'When the ticket was closed; empty while open.', {}),
    ('service_credit_claim', 'status', 'text', 'Claim status', 'submitted, approved or rejected.', {'allowed_values': ['submitted', 'approved', 'rejected'], 'role': 'dimension'}),
    ('service_credit_claim', 'claimed_at', 'date', 'Claimed on', 'When the customer filed the claim.', {}),
    ('credit_note', 'issued_on', 'date', 'Issued on', 'Date the credit note was issued.', {}),
    ('storage_usage_daily', 'usage_id', 'integer', 'Usage row ID', 'Row identifier (one row per subscription and day).', {'role': 'primary_key'}),
    ('employee', 'email', 'text', 'Work email', 'Work email address of the employee.', {'sensitivity': 'personal', 'agent_access': 'masked'}),
]

# what each column means, where its name does not say it all
DESC = {
    ('customer', 'customer_number'): 'Customer number shown on invoices (QM- followed by digits).',
    ('customer', 'legal_name'): 'Registered company name.',
    ('customer', 'account_status'): 'active: in good standing; suspended: backups stopped, usually for non-payment; closed: the customer left.',
    ('customer', 'account_manager_id'): 'Employee responsible for the customer.',
    ('workspace', 'closed_at'): 'When the workspace was closed; empty while it is in use.',
    ('workspace', 'api_rate_limit_per_min'): 'API calls allowed per minute for the workspace.',
    ('billing_account', 'cost_center_name'): 'The customer\'s own cost centre, printed on invoices.',
    ('billing_account', 'po_number'): 'Purchase order number the customer requires on invoices, if any.',
    ('plan', 'retention_days'): 'Days a restore point is kept on this plan.',
    ('plan', 'availability_commitment_pct'): 'Monthly availability the plan commits to (service credits apply below it); empty when the plan commits to none.',
    ('plan_price', 'effective_from'): 'First day this price applies.',
    ('plan_price', 'monthly_price_eur'): 'Price per month in EUR, without VAT.',
    ('plan_price', 'included_storage_gb'): 'Storage included in the monthly price, in GB.',
    ('plan_price', 'overage_rate_eur_per_gb'): 'Price per GB above the included storage, per month.',
    ('discount', 'percentage'): 'Discount in percent of the list price.',
    ('discount', 'applicable_plans'): 'Plans the discount applies to.',
    ('discount', 'is_standard'): 'True for discounts anyone in Sales may grant; false for special ones needing approval.',
    ('discount', 'proof_renewal_months'): 'How often the customer must prove eligibility again (non-profit, education), in months.',
    ('subscription', 'status'): 'active; suspended (non-payment); cancelled (will end at renewal); ended; terminated (closed for non-payment).',
    ('subscription', 'renewal_date'): 'Next renewal date.',
    ('invoice', 'total_amount_eur'): 'Invoice total in EUR, VAT included.',
    ('invoice', 'due_date'): 'Date by which the invoice must be paid.',
    ('payment', 'payment_type'): 'invoice: pays an invoice; reactivation_fee: the fee to lift a suspension.',
    ('credit_note', 'reason_code'): 'RC-01 billing error, RC-02 refund, RC-03 service credit, RC-04 goodwill.',
    ('credit_note', 'approver_id'): 'Employee who approved the credit note.',
    ('dunning_case', 'stage'): 'Where the collection process stands: reminder_1, reminder_2, final_notice, suspended, terminated, resolved.',
    ('dunning_case', 'days_past_due'): 'Days the invoice was past due when the stage was reached.',
    ('payment_plan', 'agreed_by'): 'Employee who agreed the payment plan.',
    ('vault', 'key_mode'): 'Who holds the encryption key: Quillmont or the customer.',
    ('device', 'last_backup_at'): 'When the device last completed a backup.',
    ('enrolment_code', 'code_hash'): 'Hash of the enrolment code.',
    ('restore_point', 'expires_at'): 'When the restore point is due for deletion under the plan\'s retention.',
    ('legal_hold', 'reason'): 'Why the hold was placed (legal matter reference).',
    ('storage_usage_daily', 'overage_gb'): 'GB used above the included storage that day.',
    ('support_ticket', 'ticket_type'): 'What the ticket is about. complaint: a formal complaint, with its own deadline.',
    ('support_ticket', 'priority'): 'P1 urgent (backups or restores failing), P2 high, P3 normal.',
    ('incident', 'severity'): 'SEV1 a region is down; SEV2 major degradation; SEV3 minor.',
    ('incident', 'commander_id'): 'Employee leading the incident response.',
    ('service_credit_claim', 'availability_pct'): 'Availability measured for the claimed month.',
    ('service_credit_claim', 'credit_pct'): 'Service credit granted, in percent of the monthly fee.',
    ('employee', 'full_name'): 'Full name of the employee.',
    ('employee', 'manager_id'): 'The employee\'s line manager.',
    ('expense_claim', 'total_amount_eur'): 'Total of the claim in EUR.',
}
PERSONAL = {('employee', 'full_name'), ('legal_hold', 'placed_by_user')}

# foreign key column -> the entity it points at (by key)
TARGET = {'customer_id': 'customer', 'plan_code': 'plan', 'billing_account_id': 'billing_account', 'invoice_id': 'invoice', 'ticket_id': 'support_ticket',
          'workspace_id': 'workspace', 'subscription_id': 'subscription', 'vault_id': 'vault', 'device_id': 'device', 'employee_id': 'employee',
          'discount_code': 'discount', 'account_manager_id': 'employee', 'approver_id': 'employee', 'agreed_by': 'employee', 'commander_id': 'employee',
          'manager_id': 'employee'}
OPTIONAL = {('customer', 'discount_code'), ('customer', 'account_manager_id'), ('credit_note', 'ticket_id'), ('vault', 'subscription_id'),
            ('enrolment_code', 'device_id'), ('restore_point', 'vault_id'), ('service_credit_claim', 'ticket_id'), ('deletion_certificate', 'ticket_id'),
            ('deletion_certificate', 'subscription_id'), ('employee', 'manager_id'), ('incident', 'commander_id')}
PREDICATE = {'account_manager_id': 'is managed by', 'approver_id': 'is approved by', 'agreed_by': 'is agreed by', 'commander_id': 'is led by',
             'manager_id': 'reports to'}
ROLE = {'key': 'primary_key', 'measure': 'fact_measure'}


def build():
    names = {e['key']: e['name'] for e in BASE}
    ents, rels = {}, []
    extra = {}
    for k, col, typ, bn, desc, more in EXTRA:
        extra.setdefault(k, []).append({'column': col, 'type': typ, 'business_name': bn, 'description': desc, 'sensitivity': 'internal', 'role': 'attribute', **more})
    for e in copy.deepcopy(BASE):
        k = e['key']
        if k == 'storage_usage_daily':                                     # one row per subscription and day: a row id keeps the key to one column
            e['primary_key'] = 'usage_id'
            for f in e['fields']:
                f['role'] = 'attribute' if f['column'] == 'usage_date' else f['role']
        pkc = [c.strip() for c in e['primary_key'].split(',')]
        attrs = {}
        for f in e['fields'] + extra.get(k, []):
            col = f['column']
            role = ROLE.get(f['role'], f['role'])
            if role == 'attribute' and f.get('allowed_values'):
                role = 'dimension'
            if role == 'primary_key' and (col not in pkc or (col in TARGET and TARGET[col] != k)):          # part of a composite key that also points elsewhere
                role = 'foreign_key'
            sens = 'personal' if (k, col) in PERSONAL else f.get('sensitivity') or 'internal'
            a = {'role': role, 'type': f['type'], 'business_name': f['business_name'],
                 'description': f.get('description') or DESC.get((k, col)) or f"{f['business_name']} of the {e['name'].lower()}.",
                 'sensitivity': sens, 'agent_access': f.get('agent_access') or {'restricted': 'none', 'personal': 'masked'}.get(sens, 'full'),
                 'review_status': 'confirmed_by_team'}
            if f.get('allowed_values'):
                a['allowed_values'] = [str(v) for v in f['allowed_values']]
            if role == 'foreign_key' or (col in TARGET and TARGET[col] != k):
                t = TARGET[col]
                a['role'] = 'foreign_key'
                a['references'] = names[t]
                tgt = next(x for x in BASE if x['key'] == t)
                rels.append({'id': f'R-{len(rels) + 1:03d}', 'from': e['name'], 'to': names[t],
                             'predicate': PREDICATE.get(col, 'belongs to'),
                             'cardinality': 'many-to-zero-or-one (optional)' if (k, col) in OPTIONAL else 'many-to-one',
                             'join': f"{e['semantic_table'].split('.')[1]}.{col} = {tgt['semantic_table'].split('.')[1]}.{tgt['primary_key']}",
                             'status': 'optional' if (k, col) in OPTIONAL else 'confirmed',
                             'status_detail': 'Filled only when it applies.' if (k, col) in OPTIONAL else 'Foreign key in the source system.',
                             'sentence': f"Each {e['name']} {PREDICATE.get(col, 'belongs to')} a {names[t]}."})
            attrs[col] = a
        for c in pkc:
            attrs[c]['role'] = attrs[c]['role'] if attrs[c]['role'] == 'foreign_key' else 'primary_key'
        ents[k] = {'name': e['name'], 'domain': e['domain'], 'kind': e['kind'], 'definition': e['definition'], 'semantic_table': e['semantic_table'],
                   'primary_key': e['primary_key'], 'business_key': e['business_key'], 'system_of_record': e['system_of_record'],
                   'synonyms': e['synonyms'], 'model_status': 'confirmed', 'attributes': attrs, 'calculated': {},
                   'filters': [{'name': x['name'], 'filter': x['filter'], 'description': x['description'], 'synonyms': x.get('synonyms') or [],
                                'status': 'governed' if x['status'] == 'governed' else 'working'} for x in e['filters']], 'checks': []}
    return {'ontology': {'name': 'Quillmont (fictional)', 'id': 'quillmont', 'version': '1.0', 'date': '2026-12-10',
                         'source': 'Fictional company of the Curltale AI benchmark', 'status': 'Illustrative model.',
                         'standards': [], 'how_to_read': ['One entity per business concept.', 'Amounts are in EUR.'], 'custom': {}},
            'access_policy': {'internal': 'Anyone in the company.', 'confidential': 'Financial values and legal names: people entitled to customer financials.',
                              'personal': 'Names and emails of persons: masked unless entitled.', 'restricted': 'Never returned.',
                              'row_level': 'None: access is decided per column.'},
            'entities': ents, 'relationships': rels, 'examples': []}


MODEL = build()

if __name__ == '__main__':
    sys.path.insert(0, str(HERE.parents[1]))
    from studio import excel_io
    wb = excel_io.build_workbook(MODEL)
    back, rep = excel_io.read_workbook(wb)
    print(f"{len(back['entities'])} entities, {sum(len(e['attributes']) for e in back['entities'].values())} fields, {len(back['relationships'])} relationships;"
          f" problems: {rep.errors[:5] if rep.errors else 'none'}")
    if len(sys.argv) > 1:
        pathlib.Path(sys.argv[1]).write_bytes(wb)
