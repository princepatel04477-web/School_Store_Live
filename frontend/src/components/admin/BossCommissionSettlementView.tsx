import { FormEvent, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { money, partnersApi, portalApi } from '../../api';
import { useAuth } from '../../auth';

const paiseToRupeesStr = (paise: number) => (paise / 100).toFixed(2);

export function BossCommissionSettingsView() {
  const { user } = useAuth();
  const isBoss = user?.role === 'BOSS';
  const qc = useQueryClient();

  const [schoolId, setSchoolId] = useState('');
  const [method, setMethod] = useState<'PERCENTAGE' | 'FIXED_PER_UNIT' | 'PRODUCT_SPECIFIC' | 'DEFAULT_WITH_OVERRIDES'>('PERCENTAGE');
  const [ratePercent, setRatePercent] = useState('10.00');
  const [fixedRupees, setFixedRupees] = useState('0');
  const [effectiveFrom, setEffectiveFrom] = useState(() => new Date().toISOString().slice(0, 10));
  const [notes, setNotes] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');

  const { data: schoolsData } = useQuery({
    queryKey: ['boss-comm-schools'],
    queryFn: () => portalApi.schools({ page_size: '200' }),
  });
  const schools = schoolsData?.results ?? [];

  const { data: rulesData, isLoading } = useQuery({
    queryKey: ['partner-commission-rules', schoolId],
    queryFn: () => partnersApi.commissionRules(schoolId ? { school: schoolId } : {}),
  });
  const rules = rulesData?.results ?? [];

  const createRuleMutation = useMutation({
    mutationFn: () =>
      partnersApi.createCommissionRule({
        school: schoolId,
        method,
        default_rate_percent: ratePercent,
        fixed_amount_paise: Math.round(Number(fixedRupees || '0') * 100),
        effective_from: effectiveFrom,
        active: true,
        notes,
      }),
    onSuccess: () => {
      setErr('');
      setMsg('Commission rule saved. Historical ledger entries remain preserved.');
      setNotes('');
      qc.invalidateQueries({ queryKey: ['partner-commission-rules'] });
    },
    onError: (e: Error) => setErr(e.message || 'Could not save commission rule.'),
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!schoolId) {
      setErr('Select a school.');
      return;
    }
    createRuleMutation.mutate();
  };

  return (
    <div className="panel-stack">
      <section className="panel-card">
        <div className="panel-card-head">
          <div>
            <h2>School Commission Configuration</h2>
            <p className="panel-sub">
              Configure effective-dated commission rules per school. Unconfigured schools earn no commission until configured.
            </p>
          </div>
        </div>

        {msg && <p className="tc-banner" role="status">{msg}</p>}
        {err && <p className="panel-error" role="alert">{err}</p>}

        {isBoss && (
          <form onSubmit={onSubmit} className="tc-sub" style={{ marginTop: 12 }}>
            <h3>Add / Update Effective-Dated Rule</h3>
            <div className="panel-grid-2">
              <label className="tp-field">
                <span>School *</span>
                <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)} required>
                  <option value="">Choose school</option>
                  {schools.map((s) => (
                    <option key={s.id} value={s.id}>{s.name} ({s.code})</option>
                  ))}
                </select>
              </label>
              <label className="tp-field">
                <span>Commission Method</span>
                <select value={method} onChange={(e) => setMethod(e.target.value as typeof method)}>
                  <option value="PERCENTAGE">Percentage of Net Eligible Sales</option>
                  <option value="FIXED_PER_UNIT">Fixed Amount Per Unit</option>
                  <option value="PRODUCT_SPECIFIC">Product / Category Specific</option>
                  <option value="DEFAULT_WITH_OVERRIDES">School Default with Overrides</option>
                </select>
              </label>
              <label className="tp-field">
                <span>Default Rate (%)</span>
                <input type="number" step="0.01" min="0" max="100" value={ratePercent} onChange={(e) => setRatePercent(e.target.value)} />
              </label>
              <label className="tp-field">
                <span>Fixed Amount Per Unit (Rs.)</span>
                <input type="number" step="1" min="0" value={fixedRupees} onChange={(e) => setFixedRupees(e.target.value)} />
              </label>
              <label className="tp-field">
                <span>Effective From *</span>
                <input type="date" value={effectiveFrom} onChange={(e) => setEffectiveFrom(e.target.value)} required />
              </label>
              <label className="tp-field">
                <span>Notes</span>
                <input value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="Agreement reference or notes" />
              </label>
            </div>
            <button type="submit" className="panel-btn panel-btn-primary" style={{ marginTop: 12 }} disabled={createRuleMutation.isPending}>
              {createRuleMutation.isPending ? 'Saving…' : 'Save Commission Rule'}
            </button>
          </form>
        )}

        <div style={{ overflowX: 'auto', marginTop: 16 }}>
          {isLoading ? (
            <p className="panel-sub">Loading commission rules...</p>
          ) : rules.length === 0 ? (
            <p className="panel-empty">No commission rules configured yet.</p>
          ) : (
            <table className="panel-table">
              <thead>
                <tr>
                  <th>School</th><th>Method</th><th>Default Rate</th><th>Fixed / Unit</th><th>Effective From</th><th>Status</th>
                </tr>
              </thead>
              <tbody>
                {rules.map((r) => (
                  <tr key={r.id}>
                    <td><strong>{r.school_name}</strong> ({r.school_code})</td>
                    <td>{r.method}</td>
                    <td>{r.default_rate_percent}%</td>
                    <td>{money(paiseToRupeesStr(r.fixed_amount_paise))}</td>
                    <td>{r.effective_from}{r.effective_to ? ` to ${r.effective_to}` : ''}</td>
                    <td><span className={`panel-badge ${r.active ? 'settled' : 'reversed'}`}>{r.active ? 'Active' : 'Inactive'}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>
    </div>
  );
}

export function BossSettlementManagementView() {
  const { user } = useAuth();
  const isBoss = user?.role === 'BOSS';
  const qc = useQueryClient();

  const [schoolId, setSchoolId] = useState('');
  const [amountRupees, setAmountRupees] = useState('');
  const [paymentMethod, setPaymentMethod] = useState<'BANK_TRANSFER' | 'UPI' | 'CHEQUE' | 'CASH' | 'OTHER'>('BANK_TRANSFER');
  const [txRef, setTxRef] = useState('');
  const [paymentDate, setPaymentDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [notes, setNotes] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');

  const { data: summaryData, isLoading: sumLoading } = useQuery({
    queryKey: ['partner-settlement-summary'],
    queryFn: () => partnersApi.settlementSummary(),
  });
  const summaryRows = summaryData?.results ?? [];

  const { data: historyData } = useQuery({
    queryKey: ['partner-settlement-history'],
    queryFn: () => partnersApi.settlements(),
  });
  const history = historyData?.results ?? [];

  const createSettlement = useMutation({
    mutationFn: () =>
      partnersApi.createSettlement({
        school: schoolId,
        amount_paise: Math.round(Number(amountRupees || '0') * 100),
        payment_method: paymentMethod,
        transaction_reference: txRef,
        payment_date: paymentDate,
        period_from: paymentDate,
        period_to: paymentDate,
        notes,
        idempotency_key: `ui-${schoolId}-${paymentDate}-${amountRupees}-${txRef}`,
      }),
    onSuccess: (created) => {
      setErr('');
      setMsg(`Recorded settlement ${created.settlement_number} for ${created.school_name}.`);
      setAmountRupees('');
      setTxRef('');
      setNotes('');
      qc.invalidateQueries({ queryKey: ['partner-settlement-summary'] });
      qc.invalidateQueries({ queryKey: ['partner-settlement-history'] });
    },
    onError: (e: Error) => setErr(e.message || 'Could not record settlement.'),
  });

  const reverseMutation = useMutation({
    mutationFn: (id: string) => partnersApi.reverseSettlement(id, 'Reversed by Boss'),
    onSuccess: () => {
      setMsg('Settlement reversed and ledger balance restored.');
      qc.invalidateQueries({ queryKey: ['partner-settlement-summary'] });
      qc.invalidateQueries({ queryKey: ['partner-settlement-history'] });
    },
    onError: (e: Error) => setErr(e.message || 'Could not reverse settlement.'),
  });

  const onRecordSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!schoolId || !amountRupees) {
      setErr('Select a school and enter settlement amount.');
      return;
    }
    createSettlement.mutate();
  };

  return (
    <div className="panel-stack">
      <section className="panel-card">
        <h2>Settlement Summary by School</h2>
        {msg && <p className="tc-banner" role="status">{msg}</p>}
        {err && <p className="panel-error" role="alert">{err}</p>}

        {sumLoading ? (
          <p className="panel-sub">Loading settlement balances...</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="panel-table">
              <thead>
                <tr>
                  <th>School</th><th>Total Sales</th><th>Earned</th><th>Paid</th><th>Pending</th><th>Last Settlement</th><th>Status</th>
                </tr>
              </thead>
              <tbody>
                {summaryRows.map((r) => (
                  <tr key={r.school_id}>
                    <td><strong>{r.school_name}</strong> ({r.school_code})</td>
                    <td>{money(paiseToRupeesStr(r.total_sales_paise))}</td>
                    <td>{money(paiseToRupeesStr(r.commission_earned_paise))}</td>
                    <td>{money(paiseToRupeesStr(r.commission_paid_paise))}</td>
                    <td><strong>{money(paiseToRupeesStr(r.pending_commission_paise))}</strong></td>
                    <td>{r.last_settlement_date || '-'}</td>
                    <td><span className={`panel-badge ${r.settlement_status.toLowerCase()}`}>{r.settlement_status}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {isBoss && (
        <section className="panel-card">
          <h2>Record Settlement Payment</h2>
          <form onSubmit={onRecordSubmit} className="panel-grid-2">
            <label className="tp-field">
              <span>School *</span>
              <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)} required>
                <option value="">Choose school</option>
                {summaryRows.map((r) => (
                  <option key={r.school_id} value={r.school_id}>
                    {r.school_name} (Pending: {money(paiseToRupeesStr(r.pending_commission_paise))})
                  </option>
                ))}
              </select>
            </label>
            <label className="tp-field">
              <span>Amount (Rs.) *</span>
              <input type="number" step="0.01" min="0.01" value={amountRupees} onChange={(e) => setAmountRupees(e.target.value)} required />
            </label>
            <label className="tp-field">
              <span>Payment Method</span>
              <select value={paymentMethod} onChange={(e) => setPaymentMethod(e.target.value as typeof paymentMethod)}>
                <option value="BANK_TRANSFER">Bank Transfer</option>
                <option value="UPI">UPI</option>
                <option value="CHEQUE">Cheque</option>
                <option value="CASH">Cash</option>
                <option value="OTHER">Other</option>
              </select>
            </label>
            <label className="tp-field">
              <span>Transaction Reference</span>
              <input value={txRef} onChange={(e) => setTxRef(e.target.value)} placeholder="UTR / Cheque / UPI ref" />
            </label>
            <label className="tp-field">
              <span>Payment Date</span>
              <input type="date" value={paymentDate} onChange={(e) => setPaymentDate(e.target.value)} />
            </label>
            <label className="tp-field">
              <span>Notes</span>
              <input value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="Optional notes" />
            </label>
            <div>
              <button type="submit" className="panel-btn panel-btn-primary" disabled={createSettlement.isPending}>
                {createSettlement.isPending ? 'Recording…' : 'Record Settlement'}
              </button>
            </div>
          </form>
        </section>
      )}

      <section className="panel-card">
        <h2>Settlement History</h2>
        <div style={{ overflowX: 'auto' }}>
          <table className="panel-table">
            <thead>
              <tr>
                <th>Settlement #</th><th>School</th><th>Date</th><th>Amount</th><th>Method</th><th>Reference</th><th>Status</th>{isBoss && <th>Action</th>}
              </tr>
            </thead>
            <tbody>
              {history.map((s) => (
                <tr key={s.id}>
                  <td>{s.settlement_number}</td>
                  <td>{s.school_name}</td>
                  <td>{s.payment_date}</td>
                  <td>{money(paiseToRupeesStr(s.amount_paise))}</td>
                  <td>{s.payment_method}</td>
                  <td>{s.transaction_reference || '-'}</td>
                  <td><span className={`panel-badge ${s.status.toLowerCase()}`}>{s.status}</span></td>
                  {isBoss && (
                    <td>
                      {s.status === 'COMPLETED' && s.amount_paise > 0 && (
                        <button type="button" className="panel-btn" onClick={() => reverseMutation.mutate(s.id)}>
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
      </section>
    </div>
  );
}
