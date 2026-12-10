-- Realistic values for the Quillmont benchmark database, applied after the product's synthetic build (keys and links stay as generated).
-- The reference data follows the documents (prices, discounts, plans); everything else gets believable proportions and dates around today.
-- Deterministic: r(salt, id) is a fixed number in [0,1) per row, so a rebuild gives the same data (dates move with the day it runs).
CREATE FUNCTION pg_temp.r(s text, i bigint) RETURNS float8 AS $$ SELECT ((hashtext(s || ':' || i)::bigint & 2147483647) % 100000) / 100000.0 $$ LANGUAGE sql IMMUTABLE;

-- ---------------------------------------------------------------- reference data, as the documents say
UPDATE product.plan SET plan_name = initcap(plan_code), retention_days = CASE plan_code WHEN 'essentials' THEN 30 WHEN 'business' THEN 90 WHEN 'scale' THEN 365 END,
       availability_commitment_pct = CASE plan_code WHEN 'business' THEN 99.9 WHEN 'scale' THEN 99.95 WHEN 'enterprise' THEN 99.95 END,
       has_24x7_p1_phone = plan_code IN ('scale', 'enterprise'), has_named_account_manager = plan_code = 'enterprise';
UPDATE sales.discount SET percentage = CASE discount_code WHEN 'reseller' THEN 20 WHEN 'non_profit' THEN 30 WHEN 'education' THEN 25 ELSE 35 END,
       is_standard = discount_code <> 'special', proof_renewal_months = CASE discount_code WHEN 'non_profit' THEN 12 WHEN 'education' THEN 12 END,
       description = CASE discount_code WHEN 'reseller' THEN 'Registered reseller partners' WHEN 'non_profit' THEN 'Registered non-profit organisations' WHEN 'education' THEN 'Schools and universities' ELSE 'Special deal approved by the Sales Director' END,
       applicable_plans = CASE discount_code WHEN 'non_profit' THEN 'essentials, business' ELSE 'all' END;
DELETE FROM billing.plan_price;
INSERT INTO billing.plan_price (plan_price_id, plan_code, effective_from, effective_to, monthly_price_eur, included_storage_gb, overage_rate_eur_per_gb) VALUES
  (1, 'essentials', '2025-01-01', '2026-02-28', 25, 250, 0.05), (2, 'business', '2025-01-01', '2026-02-28', 79, 1000, 0.05), (3, 'scale', '2025-01-01', '2026-02-28', 229, 8000, 0.05),
  (4, 'essentials', '2026-03-01', NULL, 29, 500, 0.04), (5, 'business', '2026-03-01', NULL, 89, 2000, 0.04), (6, 'scale', '2026-03-01', NULL, 249, 10000, 0.04);

-- ---------------------------------------------------------------- people
UPDATE people.employee SET job_role = CASE WHEN employee_id = (SELECT min(employee_id) FROM people.employee) THEN 'cfo'
         WHEN pg_temp.r('role', employee_id) < .35 THEN 'support_agent' WHEN pg_temp.r('role', employee_id) < .55 THEN 'account_manager'
         WHEN pg_temp.r('role', employee_id) < .60 THEN 'finance_lead' WHEN pg_temp.r('role', employee_id) < .65 THEN 'incident_commander' ELSE 'other' END,
       termination_date = CASE WHEN pg_temp.r('term', employee_id) < .08 THEN current_date - (pg_temp.r('termd', employee_id) * 400)::int END;

-- ---------------------------------------------------------------- customers
UPDATE crm.customer SET
  country_code = (ARRAY['DE','DE','DE','NL','NL','FR','IT','AT','BE','ES','GB','GB','CH','US'])[1 + floor(pg_temp.r('cc', customer_id) * 14)::int],
  account_status = CASE WHEN pg_temp.r('st', customer_id) < .80 THEN 'active' WHEN pg_temp.r('st', customer_id) < .88 THEN 'suspended' ELSE 'closed' END,
  channel = CASE WHEN pg_temp.r('ch', customer_id) < .7 THEN 'direct' ELSE 'reseller' END,
  discount_code = CASE WHEN pg_temp.r('dc', customer_id) < .06 THEN 'non_profit' WHEN pg_temp.r('dc', customer_id) < .10 THEN 'education' WHEN pg_temp.r('dc', customer_id) < .12 THEN 'special' END,
  created_at = current_timestamp - make_interval(days => (pg_temp.r('cr', customer_id) * 1100)::int + 1);
UPDATE crm.customer SET discount_code = 'reseller' WHERE channel = 'reseller' AND discount_code IS NULL;
UPDATE crm.customer SET vat_number = CASE WHEN country_code IN ('DE','NL','FR','IT','AT','BE','ES') AND pg_temp.r('vat', customer_id) < .75
                                          THEN country_code || lpad((abs(hashtext('v' || customer_id)) % 1000000000)::text, 9, '0') END;
UPDATE crm.customer SET account_manager_id = (SELECT employee_id FROM people.employee WHERE job_role = 'account_manager' ORDER BY pg_temp.r('am' || customer_id, employee_id) LIMIT 1);

-- ---------------------------------------------------------------- subscriptions and usage
UPDATE billing.subscription SET
  start_date = current_date - (CASE WHEN pg_temp.r('new', subscription_id) < .05 THEN pg_temp.r('sd', subscription_id) * 28 ELSE 31 + pg_temp.r('sd', subscription_id) * 1000 END)::int,
  status = CASE WHEN pg_temp.r('ss', subscription_id) < .66 THEN 'active' WHEN pg_temp.r('ss', subscription_id) < .71 THEN 'cancelled' WHEN pg_temp.r('ss', subscription_id) < .78 THEN 'suspended'
                WHEN pg_temp.r('ss', subscription_id) < .93 THEN 'ended' ELSE 'terminated' END;
UPDATE billing.subscription SET end_date = CASE WHEN status IN ('ended', 'terminated') THEN greatest(start_date + 30, current_date - (pg_temp.r('ed', subscription_id) * 200)::int) END,
       renewal_date = CASE WHEN status IN ('active', 'cancelled', 'suspended') THEN current_date + 1 + (pg_temp.r('rd', subscription_id) * (CASE billing_interval WHEN 'yearly' THEN 364 ELSE 29 END))::int END;
UPDATE billing.storage_usage_daily u SET usage_date = current_date - (pg_temp.r('ud', u.usage_id) * 40)::int,
       included_gb = coalesce((SELECT p.included_storage_gb FROM billing.subscription s JOIN billing.plan_price p ON p.plan_code = s.plan_code AND p.effective_to IS NULL WHERE s.subscription_id = u.subscription_id), 50000);
UPDATE billing.storage_usage_daily SET used_gb = round((included_gb * (0.3 + pg_temp.r('ug', usage_id) * 0.9))::numeric, 1);
UPDATE billing.storage_usage_daily SET overage_gb = greatest(0, used_gb - included_gb);

-- ---------------------------------------------------------------- invoices, payments, credit notes, dunning
UPDATE billing.invoice SET status = CASE WHEN pg_temp.r('is', invoice_id) < .84 THEN 'paid' WHEN pg_temp.r('is', invoice_id) < .98 THEN 'open' ELSE 'void' END,
       total_amount_eur = round((29 + pg_temp.r('amt', invoice_id) ^ 2 * 3000)::numeric, 2);
UPDATE billing.invoice SET issue_date = current_date - (CASE WHEN status = 'open' THEN 5 + pg_temp.r('id', invoice_id) * 100 ELSE 30 + pg_temp.r('id', invoice_id) * 500 END)::int;
UPDATE billing.invoice SET due_date = issue_date + 30;
UPDATE billing.payment SET status = CASE WHEN pg_temp.r('ps', payment_id) < .92 THEN 'succeeded' WHEN pg_temp.r('ps', payment_id) < .98 THEN 'failed' ELSE 'refunded' END,
       payment_type = CASE WHEN pg_temp.r('pt', payment_id) < .97 THEN 'invoice' ELSE 'reactivation_fee' END,
       paid_at = current_timestamp - make_interval(days => (pg_temp.r('pa', payment_id) * 500)::int);
UPDATE billing.credit_note SET
  amount_eur = round((CASE WHEN pg_temp.r('cn', credit_note_id) < .72 THEN 5 + pg_temp.r('cna', credit_note_id) * 145 WHEN pg_temp.r('cn', credit_note_id) < .95 THEN 151 + pg_temp.r('cna', credit_note_id) * 849
                           ELSE 1001 + pg_temp.r('cna', credit_note_id) * 4000 END)::numeric, 2),
  reason_code = (ARRAY['RC-01','RC-02','RC-02','RC-03','RC-03','RC-04'])[1 + floor(pg_temp.r('rc', credit_note_id) * 6)::int],
  issued_on = current_date - (pg_temp.r('cnd', credit_note_id) * 365)::int;
-- a few customers with many recent credit notes (the risk rule): their notes all fall in the last 60 days
UPDATE billing.credit_note n SET issued_on = current_date - (pg_temp.r('risk', n.credit_note_id) * 60)::int
 WHERE n.invoice_id IN (SELECT i.invoice_id FROM billing.invoice i JOIN billing.billing_account b ON b.billing_account_id = i.billing_account_id
                         WHERE b.customer_id IN (SELECT b2.customer_id FROM billing.credit_note n2 JOIN billing.invoice i2 ON i2.invoice_id = n2.invoice_id
                                                   JOIN billing.billing_account b2 ON b2.billing_account_id = i2.billing_account_id GROUP BY 1 HAVING count(*) >= 5 ORDER BY count(*) DESC, 1 LIMIT 3));
UPDATE billing.dunning_case d SET days_past_due = greatest(0, current_date - i.due_date),
       stage = CASE WHEN i.status = 'paid' THEN 'resolved' WHEN current_date - i.due_date >= 45 THEN 'suspended' WHEN current_date - i.due_date >= 30 THEN 'final_notice'
                    WHEN current_date - i.due_date >= 14 THEN 'reminder_2' WHEN current_date - i.due_date >= 7 THEN 'reminder_1' ELSE 'resolved' END,
       closed_at = CASE WHEN i.status = 'paid' THEN i.due_date + 10 END
  FROM billing.invoice i WHERE i.invoice_id = d.invoice_id;

-- ---------------------------------------------------------------- product
UPDATE product.device SET last_backup_at = current_timestamp - make_interval(hours => (CASE WHEN pg_temp.r('lb', device_id) < .78 THEN pg_temp.r('lbh', device_id) * 48 ELSE 200 + pg_temp.r('lbh', device_id) * 2000 END)::int),
       unlinked_at = CASE WHEN pg_temp.r('ul', device_id) < .08 THEN current_timestamp - make_interval(days => (pg_temp.r('uld', device_id) * 300)::int) END;
UPDATE product.enrolment_code SET created_at = current_timestamp - make_interval(days => (pg_temp.r('ec', enrolment_code_id) * 60)::int);
UPDATE product.enrolment_code SET expires_at = created_at + interval '14 days',
       used_at = CASE WHEN pg_temp.r('used', enrolment_code_id) < .7 THEN created_at + make_interval(hours => (pg_temp.r('uh', enrolment_code_id) * 200)::int) END;
UPDATE product.restore_point SET created_at = current_timestamp - make_interval(days => (pg_temp.r('rp', restore_point_id) * 420)::int),
       on_legal_hold = pg_temp.r('lh', restore_point_id) < .04;
UPDATE product.restore_point SET expires_at = created_at + make_interval(days => (ARRAY[30, 90, 365])[1 + floor(pg_temp.r('rpx', restore_point_id) * 3)::int]);
UPDATE product.legal_hold SET lifted_at = CASE WHEN pg_temp.r('lift', legal_hold_id) < .6 THEN placed_at + interval '90 days' END;

-- ---------------------------------------------------------------- support and operations
UPDATE support.ticket SET
  priority = CASE WHEN pg_temp.r('pr', ticket_id) < .10 THEN 'P1' WHEN pg_temp.r('pr', ticket_id) < .40 THEN 'P2' ELSE 'P3' END,
  ticket_type = CASE WHEN pg_temp.r('tt', ticket_id) < .08 THEN 'complaint' ELSE (ARRAY['technical','technical','question','billing','refund','sla_claim','deletion_certificate'])[1 + floor(pg_temp.r('tt2', ticket_id) * 7)::int] END,
  status = CASE WHEN pg_temp.r('ts', ticket_id) < .62 THEN 'closed' WHEN pg_temp.r('ts', ticket_id) < .75 THEN 'resolved' WHEN pg_temp.r('ts', ticket_id) < .90 THEN 'open' ELSE 'pending_customer' END,
  opened_at = current_timestamp - make_interval(days => (pg_temp.r('to', ticket_id) * 365)::int);
UPDATE support.ticket SET opened_at = current_timestamp - make_interval(days => (pg_temp.r('to', ticket_id) * 40)::int) WHERE status IN ('open', 'pending_customer');
UPDATE support.ticket SET escalated_to_complaints_officer = ticket_type = 'complaint' AND pg_temp.r('esc', ticket_id) < .3,
       closed_at = CASE WHEN status = 'closed' THEN opened_at + make_interval(days => (pg_temp.r('tc', ticket_id) * 20)::int) END;
UPDATE operations.incident SET severity = CASE WHEN pg_temp.r('sev', incident_id) < .05 THEN 'SEV1' WHEN pg_temp.r('sev', incident_id) < .25 THEN 'SEV2' ELSE 'SEV3' END,
       detected_at = current_timestamp - make_interval(days => (pg_temp.r('det', incident_id) * 700)::int + 2),
       commander_id = (SELECT employee_id FROM people.employee WHERE job_role = 'incident_commander' ORDER BY pg_temp.r('cmd' || incident_id, employee_id) LIMIT 1);
UPDATE operations.incident SET resolved_at = CASE WHEN pg_temp.r('open', incident_id) < .02 THEN NULL ELSE detected_at + make_interval(hours => (1 + pg_temp.r('dur', incident_id) * 30)::int) END;
UPDATE support.service_credit_claim SET status = CASE WHEN pg_temp.r('cs', claim_id) < .6 THEN 'approved' WHEN pg_temp.r('cs', claim_id) < .8 THEN 'rejected' ELSE 'submitted' END,
       period_end = (date_trunc('month', current_date) - make_interval(months => (pg_temp.r('pe', claim_id) * 18)::int))::date - 1;
UPDATE support.service_credit_claim SET claimed_at = period_end + (pg_temp.r('cl', claim_id) * 45)::int;
UPDATE finance.expense_claim SET expense_date = current_date - (pg_temp.r('ex', claim_id) * 300)::int;
UPDATE finance.expense_claim SET submitted_on = expense_date + (CASE WHEN pg_temp.r('late', claim_id) < .1 THEN 61 + pg_temp.r('ld', claim_id) * 60 ELSE pg_temp.r('ld', claim_id) * 30 END)::int,
       total_amount_eur = round((10 + pg_temp.r('ea', claim_id) ^ 3 * 2500)::numeric, 2);
