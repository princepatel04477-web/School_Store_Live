import { FormEvent, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  inrPaise,
  partnersApi,
  portalApi,
  type PartnerCommissionRule,
  type PartnerFinanceRow,
} from '../../api';
import { useAuth } from '../../auth';
import { Skeleton } from '../ui/Skeleton';
import '../teacher/teacher.css';
import './teacherControl.css';
import './partners.css';

type Method = PartnerCommissionRule['method'];
type OverrideType = PartnerCommissionRule['items'][number]['override_type'];

const METHOD_LABELS: Record<Method, string> = {
  PERCENTAGE: 'Percentage of sales',
  FIXED_PER_UNIT: 'Fixed amount per unit',
  PRODUCT_SPECIFIC: 'Only listed products or categories',
  DEFAULT_WITH_OVERRIDES: 'School rate with exceptions',
};

const STATUS_LABELS: Record<PartnerFinanceRow['settlement_status'], [string, string]> = {
  NOT_CONFIGURED: ['Not configured', 'warn'],
  NO_COMMISSION: ['Nothing earned yet', ''],
  OVERPAID: ['Overpaid', 'bad'],
  SETTLED: ['Settled', 'ok'],
  PARTIAL: ['Partly paid', 'warn'],
  PENDING: ['Pending', 'warn'],
};

const today = () => new Date().toISOString().slice(0, 10);
const toPaise = (rupees: string) => Math.round(Number(rupees || '0') * 100);

/** A fresh key per form, kept until the server accepts the request, so a double tap or a retry records once. */
function newKey(prefix: string) {
  const c = globalThis.crypto as Crypto | undefined;
  const id = c?.randomUUID ? c.randomUUID() : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
  return `${prefix}-${id}`;
}

function errorText(e: unknown, fallback: string) {
  return e instanceof Error && e.message ? e.message : fallback;
}

function TableSkeleton({ rows = 4 }: { rows?: number }) {
  return (
    <div aria-busy="true" aria-label="Loading" style={{ display: 'grid', gap: 8 }}>
      {Array.from({ length: rows }, (_, i) => (
        <Skeleton key={i} height={36} />
      ))}
    </div>
  );
}

function useFinanceSummary() {
  return useQuery({
    queryKey: ['partner-settlement-summary'],
    queryFn: () => partnersApi.settlementSummary(),
  });
}

type DraftItem = { key: string; target: 'category' | 'product'; id: string; type: OverrideType; rate: string; fixed: string };

/* ------------------------------------------------------------------ rules */

export function BossCommissionSettingsView() {
  const qc = useQueryClient();
  const { data: summary, isLoading: summaryLoading } = useFinanceSummary();
  const canManage = !!summary?.permissions.can_manage_commission;
  const schools = summary?.results ?? [];

  const [filterSchool, setFilterSchool] = useState('');
  const [schoolId, setSchoolId] = useState('');
  const [method, setMethod] = useState<Method>('PERCENTAGE');
  const [ratePercent, setRatePercent] = useState('10.00');
  const [fixedRupees, setFixedRupees] = useState('0');
  const [effectiveFrom, setEffectiveFrom] = useState(today);
  const [notes, setNotes] = useState('');
  const [items, setItems] = useState<DraftItem[]>([]);
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');

  const usesItems = method === 'PRODUCT_SPECIFIC' || method === 'DEFAULT_WITH_OVERRIDES';

  const { data: rulesData, isLoading } = useQuery({
    queryKey: ['partner-commission-rules', filterSchool],
    queryFn: () => partnersApi.commissionRules(filterSchool ? { school: filterSchool } : {}),
  });
  const rules = rulesData?.results ?? [];

  const { data: categories } = useQuery({
    queryKey: ['portal-categories'],
    queryFn: () => portalApi.categories(),
    enabled: canManage && usesItems,
  });
  const { data: products } = useQuery({
    queryKey: ['portal-products-for-commission'],
    queryFn: () => portalApi.products({ page_size: '200' }),
    enabled: canManage && usesItems,
  });

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ['partner-commission-rules'] });
    qc.invalidateQueries({ queryKey: ['partner-settlement-summary'] });
  };

  const createRule = useMutation({
    mutationFn: () =>
      partnersApi.createCommissionRule({
        school: schoolId,
        method,
        default_rate_percent: method === 'FIXED_PER_UNIT' || method === 'PRODUCT_SPECIFIC' ? '0' : ratePercent,
        fixed_amount_paise: method === 'FIXED_PER_UNIT' ? toPaise(fixedRupees) : 0,
        effective_from: effectiveFrom,
        active: true,
        notes,
        items: usesItems
          ? items.map((i) => ({
              category: i.target === 'category' ? i.id : null,
              product: i.target === 'product' ? i.id : null,
              override_type: i.type,
              rate_percent: i.type === 'PERCENTAGE' ? i.rate : '0',
              fixed_amount_paise: i.type === 'FIXED_PER_UNIT' ? toPaise(i.fixed) : 0,
            }))
          : [],
      }),
    onSuccess: () => {
      setErr('');
      setMsg('Rule saved. It applies to orders from its start date. Earlier earnings keep the rate they were earned at.');
      setNotes('');
      setItems([]);
      refresh();
    },
    onError: (e) => {
      setMsg('');
      setErr(errorText(e, 'Could not save the rule.'));
    },
  });

  const endRule = useMutation({
    mutationFn: ({ id, date }: { id: string; date: string }) => partnersApi.updateCommissionRule(id, { effective_to: date }),
    onSuccess: () => {
      setErr('');
      setMsg('End date saved. Add a new rule to start the next rate.');
      refresh();
    },
    onError: (e) => {
      setMsg('');
      setErr(errorText(e, 'Could not end the rule.'));
    },
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!schoolId) return setErr('Choose a school.');
    if (usesItems && items.length === 0) return setErr('Add at least one product or category.');
    if (usesItems && items.some((i) => !i.id)) return setErr('Pick a product or category on every line.');
    createRule.mutate();
  };

  const onEnd = (r: PartnerCommissionRule) => {
    const date = window.prompt(`Last day this rule applies to ${r.school_name} (YYYY-MM-DD)`, today());
    if (!date) return;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return setErr('Enter the date as YYYY-MM-DD.');
    endRule.mutate({ id: r.id, date });
  };

  const addItem = () =>
    setItems((list) => [...list, { key: newKey('i'), target: 'category', id: '', type: 'PERCENTAGE', rate: '10.00', fixed: '0' }]);
  const patchItem = (key: string, patch: Partial<DraftItem>) =>
    setItems((list) => list.map((i) => (i.key === key ? { ...i, ...patch } : i)));

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>School commission rules</h1>
          <p className="panel-sub">
            A school earns nothing until it has a rule. Each rule starts on a date. To change a rate, end the old rule and add a new one, so past earnings never change.
          </p>
        </div>
      </div>

      {msg && <p className="panel-note" role="status">{msg}</p>}
      {err && <p className="panel-error" role="alert">{err}</p>}

      {summaryLoading ? (
        <TableSkeleton rows={2} />
      ) : canManage ? (
        <section className="panel-card">
          <h2>Add a rule</h2>
          <form onSubmit={onSubmit} className="panel-form">
            <label className="tp-field">
              <span>School</span>
              <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)} required>
                <option value="">Choose school</option>
                {schools.map((s) => (
                  <option key={s.school_id} value={s.school_id}>
                    {s.school_name} ({s.school_code})
                  </option>
                ))}
              </select>
            </label>
            <label className="tp-field">
              <span>How commission is worked out</span>
              <select value={method} onChange={(e) => setMethod(e.target.value as Method)}>
                {(Object.keys(METHOD_LABELS) as Method[]).map((m) => (
                  <option key={m} value={m}>{METHOD_LABELS[m]}</option>
                ))}
              </select>
            </label>
            {(method === 'PERCENTAGE' || method === 'DEFAULT_WITH_OVERRIDES') && (
              <label className="tp-field">
                <span>School rate (%)</span>
                <input type="number" inputMode="decimal" step="0.01" min="0" max="100" value={ratePercent} onChange={(e) => setRatePercent(e.target.value)} required />
              </label>
            )}
            {method === 'FIXED_PER_UNIT' && (
              <label className="tp-field">
                <span>Amount per unit (Rs.)</span>
                <input type="number" inputMode="decimal" step="0.01" min="0" value={fixedRupees} onChange={(e) => setFixedRupees(e.target.value)} required />
              </label>
            )}
            <label className="tp-field">
              <span>Starts on</span>
              <input type="date" value={effectiveFrom} onChange={(e) => setEffectiveFrom(e.target.value)} required />
            </label>
            <label className="tp-field full">
              <span>Notes</span>
              <input value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="Agreement reference" maxLength={500} />
            </label>

            {usesItems && (
              <div className="full panel-stack" style={{ gap: 10 }}>
                <p className="panel-sub" style={{ margin: 0 }}>
                  {method === 'PRODUCT_SPECIFIC'
                    ? 'Only the products and categories below earn commission.'
                    : 'Everything earns the school rate, except the products and categories below.'}
                </p>
                {items.map((i) => (
                  <div key={i.key} className="tc-sub">
                    <div className="panel-form">
                      <label className="tp-field">
                        <span>Applies to</span>
                        <select value={i.target} onChange={(e) => patchItem(i.key, { target: e.target.value as DraftItem['target'], id: '' })}>
                          <option value="category">A category</option>
                          <option value="product">One product</option>
                        </select>
                      </label>
                      <label className="tp-field">
                        <span>{i.target === 'category' ? 'Category' : 'Product'}</span>
                        <select value={i.id} onChange={(e) => patchItem(i.key, { id: e.target.value })}>
                          <option value="">Choose</option>
                          {(i.target === 'category' ? categories?.results ?? [] : products?.results ?? []).map((o) => (
                            <option key={o.id} value={o.id}>{o.name}</option>
                          ))}
                        </select>
                      </label>
                      <label className="tp-field">
                        <span>Commission</span>
                        <select value={i.type} onChange={(e) => patchItem(i.key, { type: e.target.value as OverrideType })}>
                          <option value="PERCENTAGE">Percentage</option>
                          <option value="FIXED_PER_UNIT">Fixed per unit</option>
                          <option value="EXCLUDED">No commission</option>
                        </select>
                      </label>
                      {i.type === 'PERCENTAGE' && (
                        <label className="tp-field">
                          <span>Rate (%)</span>
                          <input type="number" inputMode="decimal" step="0.01" min="0" max="100" value={i.rate} onChange={(e) => patchItem(i.key, { rate: e.target.value })} />
                        </label>
                      )}
                      {i.type === 'FIXED_PER_UNIT' && (
                        <label className="tp-field">
                          <span>Per unit (Rs.)</span>
                          <input type="number" inputMode="decimal" step="0.01" min="0" value={i.fixed} onChange={(e) => patchItem(i.key, { fixed: e.target.value })} />
                        </label>
                      )}
                    </div>
                    <div className="panel-actions">
                      <button type="button" className="panel-btn panel-btn-danger" onClick={() => setItems((l) => l.filter((x) => x.key !== i.key))}>
                        Remove line
                      </button>
                    </div>
                  </div>
                ))}
                <div className="panel-actions">
                  <button type="button" className="panel-btn" onClick={addItem}>Add product or category</button>
                </div>
              </div>
            )}

            <div className="full panel-actions">
              <button type="submit" className="panel-btn panel-btn-primary" disabled={createRule.isPending}>
                {createRule.isPending ? 'Saving' : 'Save rule'}
              </button>
            </div>
          </form>
        </section>
      ) : (
        <p className="panel-note">You can view rules. Only the Boss, or an Admin the Boss has allowed, can add or end them.</p>
      )}

      <section className="panel-card">
        <div className="panel-card-head">
          <h2>Rules</h2>
          <div className="panel-filters">
            <select value={filterSchool} onChange={(e) => setFilterSchool(e.target.value)} aria-label="Filter by school">
              <option value="">All schools</option>
              {schools.map((s) => (
                <option key={s.school_id} value={s.school_id}>{s.school_name}</option>
              ))}
            </select>
          </div>
        </div>
        {isLoading ? (
          <TableSkeleton />
        ) : rules.length === 0 ? (
          <p className="panel-empty">No rules yet. Schools without a rule earn no commission.</p>
        ) : (
          <div className="panel-table-wrap">
            <table className="panel-table">
              <thead>
                <tr>
                  <th>School</th>
                  <th>Method</th>
                  <th className="r">Rate</th>
                  <th>Exceptions</th>
                  <th>Dates</th>
                  <th>Status</th>
                  {canManage && <th />}
                </tr>
              </thead>
              <tbody>
                {rules.map((r) => {
                  const ended = !!r.effective_to && r.effective_to < today();
                  return (
                    <tr key={r.id}>
                      <td><strong>{r.school_name}</strong><br /><small className="panel-sub">{r.school_code}</small></td>
                      <td>{METHOD_LABELS[r.method] ?? r.method}</td>
                      <td className="r">
                        {r.method === 'FIXED_PER_UNIT'
                          ? `${inrPaise(r.fixed_amount_paise)} / unit`
                          : r.method === 'PRODUCT_SPECIFIC'
                            ? '-'
                            : `${r.default_rate_percent}%`}
                      </td>
                      <td>
                        {r.items.length === 0
                          ? '-'
                          : r.items.map((i) => (
                              <div key={i.id}>
                                {i.product_name || i.category_name}:{' '}
                                {i.override_type === 'EXCLUDED'
                                  ? 'none'
                                  : i.override_type === 'PERCENTAGE'
                                    ? `${i.rate_percent}%`
                                    : `${inrPaise(i.fixed_amount_paise)} / unit`}
                              </div>
                            ))}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        {r.effective_from}
                        <br />
                        <small className="panel-sub">{r.effective_to ? `to ${r.effective_to}` : 'no end date'}</small>
                      </td>
                      <td>
                        <span className={`panel-badge ${r.active && !ended ? 'ok' : ''}`}>{!r.active ? 'Off' : ended ? 'Ended' : 'Active'}</span>
                      </td>
                      {canManage && (
                        <td>
                          {r.active && !r.effective_to && (
                            <button type="button" className="panel-btn" onClick={() => onEnd(r)} disabled={endRule.isPending}>
                              End rule
                            </button>
                          )}
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

/* ------------------------------------------------------------ settlements */

export function BossSettlementManagementView() {
  const { user } = useAuth();
  const isBoss = user?.role === 'BOSS';
  const qc = useQueryClient();

  const { data: summary, isLoading: sumLoading, isError: sumError, refetch } = useFinanceSummary();
  const rows = summary?.results ?? [];
  const canRecord = !!summary?.permissions.can_record_settlements;

  const [schoolId, setSchoolId] = useState('');
  const [amountRupees, setAmountRupees] = useState('');
  const [paymentMethod, setPaymentMethod] = useState('BANK_TRANSFER');
  const [txRef, setTxRef] = useState('');
  const [paymentDate, setPaymentDate] = useState(today);
  const [periodFrom, setPeriodFrom] = useState(() => `${today().slice(0, 8)}01`);
  const [periodTo, setPeriodTo] = useState(today);
  const [notes, setNotes] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const settlementKey = useRef(newKey('settle'));

  const { data: historyData, isLoading: histLoading } = useQuery({
    queryKey: ['partner-settlement-history'],
    queryFn: () => partnersApi.settlements(),
  });
  const history = historyData?.results ?? [];

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ['partner-settlement-summary'] });
    qc.invalidateQueries({ queryKey: ['partner-settlement-history'] });
  };

  const createSettlement = useMutation({
    mutationFn: () =>
      partnersApi.createSettlement({
        school: schoolId,
        amount_paise: toPaise(amountRupees),
        payment_method: paymentMethod,
        transaction_reference: txRef,
        payment_date: paymentDate,
        period_from: periodFrom,
        period_to: periodTo,
        notes,
        idempotency_key: settlementKey.current,
      }),
    onSuccess: (created) => {
      settlementKey.current = newKey('settle');
      setErr('');
      setMsg(`Recorded ${created.settlement_number} for ${created.school_name}: ${inrPaise(created.amount_paise)}.`);
      setAmountRupees('');
      setTxRef('');
      setNotes('');
      refresh();
    },
    onError: (e) => {
      setMsg('');
      setErr(errorText(e, 'Could not record the payment.'));
    },
  });

  const reverseSettlement = useMutation({
    mutationFn: ({ id, reason }: { id: string; reason: string }) => partnersApi.reverseSettlement(id, reason),
    onSuccess: () => {
      setErr('');
      setMsg('Payment reversed. The amount is pending again.');
      refresh();
    },
    onError: (e) => {
      setMsg('');
      setErr(errorText(e, 'Could not reverse the payment.'));
    },
  });

  const selected = rows.find((r) => r.school_id === schoolId);

  const onRecord = (e: FormEvent) => {
    e.preventDefault();
    if (!schoolId) return setErr('Choose a school.');
    const paise = toPaise(amountRupees);
    if (!(paise > 0)) return setErr('Enter an amount above zero.');
    if (periodFrom > periodTo) return setErr('The period start must be on or before its end.');
    if (selected && paise > selected.pending_commission_paise) {
      return setErr(`That is more than the ${inrPaise(selected.pending_commission_paise)} pending for this school.`);
    }
    createSettlement.mutate();
  };

  const onReverse = (id: string, number: string, amount: number) => {
    const reason = window.prompt(`Reverse ${number} (${inrPaise(amount)})? The amount becomes pending again. Reason:`);
    if (reason === null) return;
    if (!reason.trim()) return setErr('Enter a reason to reverse a payment.');
    reverseSettlement.mutate({ id, reason: reason.trim() });
  };

  const totals = rows.reduce(
    (t, r) => ({
      sales: t.sales + r.total_sales_paise,
      earned: t.earned + r.commission_earned_paise,
      paid: t.paid + r.commission_paid_paise,
      pending: t.pending + r.pending_commission_paise,
    }),
    { sales: 0, earned: 0, paid: 0, pending: 0 }
  );

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>Commission and payments</h1>
          <p className="panel-sub">
            A sale counts once the order is delivered and paid, or delivered for cash on delivery. Refunds, returns and size exchanges adjust the commission on their own.
          </p>
        </div>
      </div>

      {msg && <p className="panel-note" role="status">{msg}</p>}
      {err && <p className="panel-error" role="alert">{err}</p>}

      {sumLoading ? (
        <TableSkeleton rows={2} />
      ) : (
        <div className="panel-kpis">
          <div className="stat"><span>Net sales</span><strong>{inrPaise(totals.sales)}</strong></div>
          <div className="stat"><span>Commission earned</span><strong>{inrPaise(totals.earned)}</strong></div>
          <div className="stat"><span>Paid to schools</span><strong>{inrPaise(totals.paid)}</strong></div>
          <div className="stat"><span>Pending</span><strong>{inrPaise(totals.pending)}</strong></div>
        </div>
      )}

      <section className="panel-card">
        <h2>By school</h2>
        {sumError ? (
          <div className="panel-actions">
            <p className="panel-error" role="alert">Could not load the school balances.</p>
            <button type="button" className="panel-btn" onClick={() => refetch()}>Try again</button>
          </div>
        ) : sumLoading ? (
          <TableSkeleton />
        ) : rows.length === 0 ? (
          <p className="panel-empty">No schools assigned to you yet.</p>
        ) : (
          <div className="panel-table-wrap">
            <table className="panel-table">
              <thead>
                <tr>
                  <th>School</th>
                  <th className="r">Orders</th>
                  <th className="r">Units</th>
                  <th className="r">Net sales</th>
                  <th className="r">Earned</th>
                  <th className="r">Paid</th>
                  <th className="r">Pending</th>
                  <th>Last paid</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => {
                  const [label, tone] = STATUS_LABELS[r.settlement_status] ?? [r.settlement_status, ''];
                  return (
                    <tr key={r.school_id}>
                      <td>
                        <strong>{r.school_name}</strong>
                        <br />
                        <small className="panel-sub">{r.school_code}{r.city_name ? `, ${r.city_name}` : ''}</small>
                      </td>
                      <td className="r">{r.total_orders}</td>
                      <td className="r">{r.total_units}</td>
                      <td className="r">{inrPaise(r.total_sales_paise)}</td>
                      <td className="r">{inrPaise(r.commission_earned_paise)}</td>
                      <td className="r">{inrPaise(r.commission_paid_paise)}</td>
                      <td className="r"><strong>{inrPaise(r.pending_commission_paise)}</strong></td>
                      <td>{r.last_settlement_date || '-'}</td>
                      <td><span className={`panel-badge ${tone}`}>{label}</span></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {summary && !canRecord && (
        <p className="panel-note">You can view payments. Only the Boss, or an Admin the Boss has allowed, can record payments or refunds.</p>
      )}

      {canRecord && (
        <section className="panel-card">
          <h2>Record a payment to a school</h2>
          <form onSubmit={onRecord} className="panel-form">
            <label className="tp-field full">
              <span>School</span>
              <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)} required>
                <option value="">Choose school</option>
                {rows.filter((r) => r.commission_configured).map((r) => (
                  <option key={r.school_id} value={r.school_id}>
                    {r.school_name}, pending {inrPaise(r.pending_commission_paise)}
                  </option>
                ))}
              </select>
            </label>
            <label className="tp-field">
              <span>Amount (Rs.)</span>
              <input type="number" inputMode="decimal" step="0.01" min="0.01" value={amountRupees} onChange={(e) => setAmountRupees(e.target.value)} required />
            </label>
            <label className="tp-field">
              <span>Paid by</span>
              <select value={paymentMethod} onChange={(e) => setPaymentMethod(e.target.value)}>
                <option value="BANK_TRANSFER">Bank transfer</option>
                <option value="UPI">UPI</option>
                <option value="CHEQUE">Cheque</option>
                <option value="CASH">Cash</option>
                <option value="OTHER">Other</option>
              </select>
            </label>
            <label className="tp-field">
              <span>Reference</span>
              <input value={txRef} onChange={(e) => setTxRef(e.target.value)} placeholder="UTR, cheque or UPI number" maxLength={120} />
            </label>
            <label className="tp-field">
              <span>Paid on</span>
              <input type="date" value={paymentDate} onChange={(e) => setPaymentDate(e.target.value)} required />
            </label>
            <label className="tp-field">
              <span>For sales from</span>
              <input type="date" value={periodFrom} onChange={(e) => setPeriodFrom(e.target.value)} required />
            </label>
            <label className="tp-field">
              <span>For sales to</span>
              <input type="date" value={periodTo} onChange={(e) => setPeriodTo(e.target.value)} required />
            </label>
            <label className="tp-field full">
              <span>Notes</span>
              <input value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={500} />
            </label>
            <div className="full panel-actions">
              <button type="submit" className="panel-btn panel-btn-primary" disabled={createSettlement.isPending}>
                {createSettlement.isPending ? 'Recording' : 'Record payment'}
              </button>
            </div>
          </form>
        </section>
      )}

      {canRecord && <RefundForm onDone={refresh} />}

      <section className="panel-card">
        <h2>Payment history</h2>
        {histLoading ? (
          <TableSkeleton />
        ) : history.length === 0 ? (
          <p className="panel-empty">No payments recorded yet.</p>
        ) : (
          <div className="panel-table-wrap">
            <table className="panel-table">
              <thead>
                <tr>
                  <th>Number</th>
                  <th>School</th>
                  <th>Paid on</th>
                  <th className="r">Amount</th>
                  <th>Method</th>
                  <th>Reference</th>
                  <th>Status</th>
                  {isBoss && <th />}
                </tr>
              </thead>
              <tbody>
                {history.map((s) => (
                  <tr key={s.id}>
                    <td style={{ whiteSpace: 'nowrap' }}>{s.settlement_number}</td>
                    <td>{s.school_name}</td>
                    <td style={{ whiteSpace: 'nowrap' }}>{s.payment_date}</td>
                    <td className="r">{inrPaise(s.amount_paise)}</td>
                    <td>{s.payment_method.replace('_', ' ').toLowerCase()}</td>
                    <td>{s.transaction_reference || '-'}</td>
                    <td>
                      <span className={`panel-badge ${s.status === 'COMPLETED' ? 'ok' : s.status === 'REVERSED' ? 'bad' : 'warn'}`}>
                        {s.status.toLowerCase()}
                      </span>
                    </td>
                    {isBoss && (
                      <td>
                        {s.status === 'COMPLETED' && s.amount_paise > 0 && (
                          <button
                            type="button"
                            className="panel-btn panel-btn-danger"
                            disabled={reverseSettlement.isPending}
                            onClick={() => onReverse(s.id, s.settlement_number, s.amount_paise)}
                          >
                            Reverse
                          </button>
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <ReportDownloads rows={rows} />

      {isBoss && <AdminGrantsCard />}
    </div>
  );
}

/* ---------------------------------------------------------------- refunds */

function RefundForm({ onDone }: { onDone: () => void }) {
  const [orderNumber, setOrderNumber] = useState('');
  const [amountRupees, setAmountRupees] = useState('');
  const [reason, setReason] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const key = useRef(newKey('refund'));

  const save = useMutation({
    mutationFn: () =>
      partnersApi.recordRefund({
        order_number: orderNumber.trim(),
        amount_paise: toPaise(amountRupees),
        reason: reason.trim(),
        idempotency_key: key.current,
      }),
    onSuccess: (r) => {
      key.current = newKey('refund');
      setErr('');
      setMsg(r.created ? `Refund of ${inrPaise(r.amount_paise)} recorded. Commission adjusted.` : 'This refund was already recorded.');
      setOrderNumber('');
      setAmountRupees('');
      setReason('');
      onDone();
    },
    onError: (e) => {
      setMsg('');
      setErr(errorText(e, 'Could not record the refund.'));
    },
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!orderNumber.trim()) return setErr('Enter the order number.');
    if (!(toPaise(amountRupees) > 0)) return setErr('Enter an amount above zero.');
    save.mutate();
  };

  return (
    <section className="panel-card">
      <h2>Record a part refund</h2>
      <p className="panel-sub" style={{ marginTop: -6, marginBottom: 12 }}>
        For money given back outside Razorpay. Razorpay refunds are picked up on their own.
      </p>
      {msg && <p className="panel-note" role="status" style={{ marginBottom: 12 }}>{msg}</p>}
      {err && <p className="panel-error" role="alert" style={{ marginBottom: 12 }}>{err}</p>}
      <form onSubmit={onSubmit} className="panel-form">
        <label className="tp-field">
          <span>Order number</span>
          <input value={orderNumber} onChange={(e) => setOrderNumber(e.target.value)} autoCapitalize="characters" required />
        </label>
        <label className="tp-field">
          <span>Amount refunded (Rs.)</span>
          <input type="number" inputMode="decimal" step="0.01" min="0.01" value={amountRupees} onChange={(e) => setAmountRupees(e.target.value)} required />
        </label>
        <label className="tp-field full">
          <span>Reason</span>
          <input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={200} />
        </label>
        <div className="full panel-actions">
          <button type="submit" className="panel-btn panel-btn-primary" disabled={save.isPending}>
            {save.isPending ? 'Saving' : 'Record refund'}
          </button>
        </div>
      </form>
    </section>
  );
}

/* ---------------------------------------------------------------- reports */

function ReportDownloads({ rows }: { rows: PartnerFinanceRow[] }) {
  const [schoolId, setSchoolId] = useState('');
  const [reportType, setReportType] = useState('sales');
  const [preset, setPreset] = useState('this_month');
  const [busy, setBusy] = useState('');
  const [err, setErr] = useState('');

  const download = async (format: 'pdf' | 'xlsx' | 'csv') => {
    const school = rows.find((r) => r.school_id === schoolId);
    if (!school) return setErr('Choose a school.');
    setErr('');
    setBusy(format);
    try {
      await partnersApi.downloadReport(
        { school: school.school_id, report_type: reportType, format, preset },
        `${school.school_code.toLowerCase()}-${reportType}.${format}`
      );
    } catch (e) {
      setErr(errorText(e, 'Could not download the report.'));
    } finally {
      setBusy('');
    }
  };

  return (
    <section className="panel-card">
      <h2>School reports</h2>
      {err && <p className="panel-error" role="alert" style={{ marginBottom: 12 }}>{err}</p>}
      <div className="panel-form">
        <label className="tp-field full">
          <span>School</span>
          <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)}>
            <option value="">Choose school</option>
            {rows.map((r) => (
              <option key={r.school_id} value={r.school_id}>{r.school_name}</option>
            ))}
          </select>
        </label>
        <label className="tp-field">
          <span>Report</span>
          <select value={reportType} onChange={(e) => setReportType(e.target.value)}>
            <option value="sales">Sales summary</option>
            <option value="products">By product</option>
            <option value="classes">By class</option>
            <option value="commission">Commission entries</option>
            <option value="settlements">Payments</option>
          </select>
        </label>
        <label className="tp-field">
          <span>Period</span>
          <select value={preset} onChange={(e) => setPreset(e.target.value)}>
            <option value="this_month">This month</option>
            <option value="prev_month">Previous month</option>
            <option value="30d">Last 30 days</option>
            <option value="academic_session">Academic session</option>
          </select>
        </label>
        <div className="full panel-actions">
          {(['pdf', 'xlsx', 'csv'] as const).map((f) => (
            <button key={f} type="button" className="panel-btn" disabled={!!busy} onClick={() => void download(f)}>
              {busy === f ? 'Preparing' : f === 'xlsx' ? 'Excel' : f.toUpperCase()}
            </button>
          ))}
        </div>
      </div>
    </section>
  );
}

/* ----------------------------------------------------------- admin grants */

function AdminGrantsCard() {
  const qc = useQueryClient();
  const [err, setErr] = useState('');
  const { data, isLoading } = useQuery({ queryKey: ['partner-admin-grants'], queryFn: () => partnersApi.adminGrants() });
  const save = useMutation({
    mutationFn: partnersApi.setAdminGrant,
    onSuccess: (res) => {
      setErr('');
      qc.setQueryData(['partner-admin-grants'], res);
    },
    onError: (e) => setErr(errorText(e, 'Could not change the permission.')),
  });
  const admins = data?.results ?? [];

  return (
    <section className="panel-card">
      <h2>What city Admins may do</h2>
      <p className="panel-sub" style={{ marginTop: -6, marginBottom: 12 }}>
        Admins always see their own schools. Switch these on to let one also change rules or record payments for those schools.
      </p>
      {err && <p className="panel-error" role="alert" style={{ marginBottom: 12 }}>{err}</p>}
      {isLoading ? (
        <TableSkeleton rows={2} />
      ) : admins.length === 0 ? (
        <p className="panel-empty">No Admin accounts.</p>
      ) : (
        <div className="panel-table-wrap">
          <table className="panel-table">
            <thead>
              <tr>
                <th>Admin</th>
                <th>Covers</th>
                <th>Change rules</th>
                <th>Record payments</th>
              </tr>
            </thead>
            <tbody>
              {admins.map((a) => (
                <tr key={a.admin_id}>
                  <td>
                    <strong>{a.name}</strong>
                    <br />
                    <small className="panel-sub">{a.username}{a.is_active ? '' : ', disabled'}</small>
                  </td>
                  <td>{a.school_name || a.city_name || 'No city set'}</td>
                  <td>
                    <label className="panel-check">
                      <input
                        type="checkbox"
                        checked={a.can_manage_commission}
                        disabled={save.isPending || !a.city_name}
                        onChange={(e) => save.mutate({ admin_id: a.admin_id, can_manage_commission: e.target.checked })}
                      />
                      <span>{a.can_manage_commission ? 'Allowed' : 'No'}</span>
                    </label>
                  </td>
                  <td>
                    <label className="panel-check">
                      <input
                        type="checkbox"
                        checked={a.can_record_settlements}
                        disabled={save.isPending || !a.city_name}
                        onChange={(e) => save.mutate({ admin_id: a.admin_id, can_record_settlements: e.target.checked })}
                      />
                      <span>{a.can_record_settlements ? 'Allowed' : 'No'}</span>
                    </label>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
