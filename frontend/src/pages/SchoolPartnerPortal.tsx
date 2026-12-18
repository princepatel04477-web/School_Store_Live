import { FormEvent, useMemo, useState } from 'react';
import { Route, Routes } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { inrPaise, money, num, partnersApi } from '../api';
import { useAuth } from '../auth';
import { PanelShell, type PanelNavItem } from '../components/admin/PanelShell';
import '../components/teacher/teacher.css';
import '../components/admin/teacherControl.css';
import '../components/admin/partners.css';
import {
  CHART_COLORS,
  ChartSkeleton,
  KpiSkeleton,
  KpiTile,
  TrendChart,
} from '../components/admin/charts';
import {
  BarChart,
  Download,
  KeyIcon,
  Overview,
  Package,
  Receipt,
  SchoolBuilding,
} from '../components/ui/icons';

const NAV: PanelNavItem[] = [
  { to: '', label: 'Dashboard', icon: Overview, end: true },
  { to: 'sales', label: 'Uniform Sales', icon: BarChart },
  { to: 'commission', label: 'My Commission', icon: Receipt },
  { to: 'settlements', label: 'Settlements', icon: Package },
  { to: 'reports', label: 'Reports', icon: Download },
  { to: 'profile', label: 'School Profile', icon: SchoolBuilding },
  { to: 'change-password', label: 'Change Password', icon: KeyIcon },
];

const PRESETS = [
  ['today', 'Today'],
  ['yesterday', 'Yesterday'],
  ['7d', 'Last 7 days'],
  ['30d', 'Last 30 days'],
  ['this_month', 'This month'],
  ['prev_month', 'Previous month'],
  ['academic_session', 'Academic session'],
  ['financial_year', 'Financial year'],
  ['custom', 'Custom range'],
] as const;


function useDateFilter() {
  const [preset, setPreset] = useState<string>('30d');
  const [dateFrom, setDateFrom] = useState<string>('');
  const [dateTo, setDateTo] = useState<string>('');

  const params = useMemo(() => {
    const p: Record<string, string> = { preset };
    if (preset === 'custom' && dateFrom && dateTo) {
      p.date_from = dateFrom;
      p.date_to = dateTo;
    }
    return p;
  }, [preset, dateFrom, dateTo]);

  return { preset, setPreset, dateFrom, setDateFrom, dateTo, setDateTo, params };
}

function DateRangeBar({
  preset,
  setPreset,
  dateFrom,
  setDateFrom,
  dateTo,
  setDateTo,
}: ReturnType<typeof useDateFilter>) {
  return (
    <div className="panel-filters">
      <div className="panel-chips" role="group" aria-label="Date range">
        {PRESETS.map(([key, label]) => (
          <button
            key={key}
            type="button"
            className={`panel-chip ${preset === key ? 'active' : ''}`}
            onClick={() => setPreset(key)}
          >
            {label}
          </button>
        ))}
      </div>
      {preset === 'custom' && (
        <div className="panel-dates">
          <input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} aria-label="From date" />
          <span>to</span>
          <input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} aria-label="To date" />
        </div>
      )}
    </div>
  );
}

export default function SchoolPartnerPortal() {
  const { user } = useAuth();
  const filter = useDateFilter();
  const { data: dash } = useQuery({
    queryKey: ['partner', 'dashboard', filter.params],
    queryFn: () => partnersApi.dashboard(filter.params),
    enabled: !user?.must_change_password,
  });

  if (user?.must_change_password) {
    return (
      <PanelShell base="/school/dashboard" role="School Partner" context="Password update required" nav={[{ to: 'change-password', label: 'Change Password', icon: KeyIcon }]}>
        <PartnerChangePasswordView />
      </PanelShell>
    );
  }

  const contextText = dash
    ? `${dash.school.name} (${dash.school.code}) · ${dash.school.city} · AY ${dash.school.academic_session}`
    : user?.school_name || 'School Partner';

  return (
    <PanelShell base="/school/dashboard" role="School Partner" context={contextText} nav={NAV}>
      <Routes>
        <Route index element={<PartnerDashboardView filter={filter} />} />
        <Route path="sales" element={<PartnerSalesView filter={filter} />} />
        <Route path="commission" element={<PartnerCommissionView filter={filter} />} />
        <Route path="settlements" element={<PartnerSettlementsView />} />
        <Route path="reports" element={<PartnerReportsView filter={filter} />} />
        <Route path="profile" element={<PartnerProfileView />} />
        <Route path="change-password" element={<PartnerChangePasswordView />} />
      </Routes>
    </PanelShell>
  );
}

function PartnerDashboardView({ filter }: { filter: ReturnType<typeof useDateFilter> }) {
  const [metric, setMetric] = useState<'units' | 'sales_paise' | 'commission_paise'>('sales_paise');

  const { data: dash, isLoading, isError, refetch } = useQuery({
    queryKey: ['partner', 'dashboard', filter.params],
    queryFn: () => partnersApi.dashboard(filter.params),
  });
  const { data: analytics, isLoading: analyticsLoading } = useQuery({
    queryKey: ['partner', 'analytics', filter.params],
    queryFn: () => partnersApi.analytics(filter.params),
  });

  const trendPoints = useMemo(
    () =>
      (analytics?.trend ?? []).map((pt) => ({
        date: pt.date,
        value: metric === 'units' ? pt.units : Math.round(pt[metric] / 100),
      })),
    [analytics, metric]
  );

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>{dash?.school.name || 'School Partner Dashboard'}</h1>
          <p className="panel-sub">
            {dash
              ? `${dash.school.code} · ${dash.school.city} · Academic Session ${dash.school.academic_session} · Updated ${new Date(dash.last_updated).toLocaleString('en-IN')}`
              : 'Loading school metrics...'}
          </p>
        </div>
        {dash?.school.logo_url && (
          <img
            src={dash.school.logo_url}
            alt={dash.school.name}
            style={{ width: 48, height: 48, objectFit: 'contain', borderRadius: 4, border: '1px solid var(--line)' }}
          />
        )}
      </div>

      <DateRangeBar {...filter} />

      {isError && (
        <div className="panel-card" role="alert">
          <p>Could not load dashboard metrics.</p>
          <button type="button" className="panel-btn" onClick={() => refetch()}>Retry</button>
        </div>
      )}

      {isLoading ? (
        <KpiSkeleton count={6} />
      ) : dash ? (
        <div className="panel-kpis">
          <KpiTile label="Total Uniforms Sold" value={`${num(dash.kpis.total_uniforms_sold)} units`} />
          <KpiTile label="Total Orders" value={`${num(dash.kpis.total_orders)} orders`} />
          <KpiTile label="Total Net Sales" value={inrPaise(dash.kpis.total_net_sales_paise)} />
          <KpiTile label="Commission Earned" value={inrPaise(dash.kpis.commission_earned_paise)} />
          <KpiTile label="Commission Paid" value={inrPaise(dash.kpis.commission_paid_paise)} />
          <KpiTile
            label="Pending Commission"
            value={inrPaise(dash.kpis.pending_commission_paise)}
            hint={dash.active_commission_rule ? dash.active_commission_rule.method_label : 'Commission not configured'}
          />
        </div>
      ) : null}

      <section className="panel-card">
        <div className="panel-card-head">
          <h2>Sales Trend</h2>
          <div className="panel-chips">
            <button type="button" className={`panel-chip ${metric === 'units' ? 'active' : ''}`} onClick={() => setMetric('units')}>
              Units sold
            </button>
            <button type="button" className={`panel-chip ${metric === 'sales_paise' ? 'active' : ''}`} onClick={() => setMetric('sales_paise')}>
              Sales amount
            </button>
            <button type="button" className={`panel-chip ${metric === 'commission_paise' ? 'active' : ''}`} onClick={() => setMetric('commission_paise')}>
              Commission earned
            </button>
          </div>
        </div>
        {analyticsLoading ? (
          <ChartSkeleton />
        ) : trendPoints.length === 0 ? (
          <p className="panel-empty">No completed orders in this period.</p>
        ) : (
          <TrendChart
            data={trendPoints}
            unit={metric === 'units' ? 'count' : 'money'}
            series={[{
              key: 'value',
              name: metric === 'units' ? 'Units' : metric === 'sales_paise' ? 'Sales (Rs.)' : 'Commission (Rs.)',
              color: CHART_COLORS[0],
            }]}
          />
        )}
      </section>

      {analytics && (
        <div className="panel-grid-2">
          <section className="panel-card">
            <h2>Best-Selling Products</h2>
            {analytics.best_sellers.length === 0 ? (
              <p className="panel-empty">No product sales in this period.</p>
            ) : (
              <div className="panel-table-wrap"><table className="panel-table">
                <thead>
                  <tr><th>Product</th><th>Net Qty</th><th>Net Sales</th></tr>
                </thead>
                <tbody>
                  {analytics.best_sellers.map((b) => (
                    <tr key={b.product_id}>
                      <td>{b.product_name}</td>
                      <td>{num(b.net_quantity_sold)}</td>
                      <td>{inrPaise(b.net_sales_paise)}</td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            )}
          </section>

          <section className="panel-card">
            <h2>Returns &amp; Cancellations</h2>
            <dl className="panel-dl">
              <div><dt>Cancelled units</dt><dd>{num(analytics.returns.cancelled_units)}</dd></div>
              <div><dt>Returned units</dt><dd>{num(analytics.returns.returned_units)}</dd></div>
              <div><dt>Refunded amount</dt><dd>{inrPaise(analytics.returns.refunded_amount_paise)}</dd></div>
              <div><dt>Commission adjustments</dt><dd>{inrPaise(analytics.returns.commission_adjustments_paise)}</dd></div>
            </dl>
          </section>
        </div>
      )}
    </div>
  );
}

function PartnerSalesView({ filter }: { filter: ReturnType<typeof useDateFilter> }) {
  const { data: analytics, isLoading } = useQuery({
    queryKey: ['partner', 'analytics', filter.params],
    queryFn: () => partnersApi.analytics(filter.params),
  });

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>Uniform Sales Analytics</h1>
          <p className="panel-sub">Product-wise and aggregated class-wise sales for your school.</p>
        </div>
      </div>

      <DateRangeBar {...filter} />

      <section className="panel-card">
        <h2>Product-Wise Sales</h2>
        {isLoading ? (
          <ChartSkeleton />
        ) : !analytics || analytics.products.length === 0 ? (
          <p className="panel-empty">No product sales in the selected period.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <div className="panel-table-wrap"><table className="panel-table">
              <thead>
                <tr>
                  <th>Product</th>
                  <th>Category</th>
                  <th>Qty Sold</th>
                  <th>Returned</th>
                  <th>Net Qty</th>
                  <th>Net Sales</th>
                  <th>Commission</th>
                </tr>
              </thead>
              <tbody>
                {analytics.products.map((p) => (
                  <tr key={p.product_id}>
                    <td style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      {p.image_url && (
                        <img src={p.image_url} alt="" style={{ width: 32, height: 32, objectFit: 'cover', borderRadius: 3 }} />
                      )}
                      <span>{p.product_name}</span>
                    </td>
                    <td>{p.category}</td>
                    <td>{num(p.quantity_sold)}</td>
                    <td>{num(p.returned_quantity)}</td>
                    <td>{num(p.net_quantity_sold)}</td>
                    <td>{inrPaise(p.net_sales_paise)}</td>
                    <td>{inrPaise(p.commission_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          </div>
        )}
      </section>

      <section className="panel-card">
        <h2>Class-Wise Sales (Aggregated)</h2>
        {!analytics || analytics.classes.length === 0 ? (
          <p className="panel-empty">No class-level sales in the selected period.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <div className="panel-table-wrap"><table className="panel-table">
              <thead>
                <tr><th>Class</th><th>Units Sold</th><th>Orders</th><th>Net Sales</th><th>Commission</th></tr>
              </thead>
              <tbody>
                {analytics.classes.map((c) => (
                  <tr key={c.class_name}>
                    <td>{c.class_name}</td>
                    <td>{num(c.units_sold)}</td>
                    <td>{num(c.orders)}</td>
                    <td>{inrPaise(c.net_sales_paise)}</td>
                    <td>{inrPaise(c.commission_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          </div>
        )}
      </section>
    </div>
  );
}

function PartnerCommissionView({ filter }: { filter: ReturnType<typeof useDateFilter> }) {
  const { data, isLoading } = useQuery({
    queryKey: ['partner', 'my-commission', filter.params],
    queryFn: () => partnersApi.myCommission(filter.params),
  });

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>My Commission</h1>
          <p className="panel-sub">
            {data?.active_commission_rule
              ? `Active arrangement: ${data.active_commission_rule.method_label} (effective ${data.active_commission_rule.effective_from})`
              : 'Commission not configured'}
          </p>
        </div>
      </div>

      <DateRangeBar {...filter} />

      {isLoading ? (
        <KpiSkeleton count={4} />
      ) : data ? (
        <>
          <div className="panel-kpis">
            <KpiTile label="Period Gross Commission" value={inrPaise(data.kpis.period_gross_commission_paise)} />
            <KpiTile label="Period Refund Adjustments" value={inrPaise(data.kpis.period_refund_adjustments_paise)} />
            <KpiTile label="Period Net Commission" value={inrPaise(data.kpis.period_net_commission_paise)} />
            <KpiTile
              label="Lifetime Pending Balance"
              value={inrPaise(data.kpis.pending_commission_paise)}
              hint={`Settled: ${inrPaise(data.kpis.commission_paid_paise)}`}
            />
          </div>

          <section className="panel-card">
            <h2>Commission Ledger</h2>
            {data.ledger.length === 0 ? (
              <p className="panel-empty">No commission entries in this period.</p>
            ) : (
              <div style={{ overflowX: 'auto' }}>
                <div className="panel-table-wrap"><table className="panel-table">
                  <thead>
                    <tr>
                      <th>Date</th><th>Order</th><th>Product</th><th>Type</th><th>Qty</th><th>Eligible Sales</th><th>Rate</th><th>Commission</th><th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.ledger.map((e) => (
                      <tr key={e.id}>
                        <td>{e.transaction_date}</td>
                        <td>{e.order_number}</td>
                        <td>{e.product_name}</td>
                        <td>{e.entry_type}</td>
                        <td>{e.eligible_quantity}</td>
                        <td>{inrPaise(e.eligible_amount_paise)}</td>
                        <td>{e.applied_rate_label}</td>
                        <td>{inrPaise(e.commission_paise)}</td>
                        <td><span className={`panel-badge ${e.status.toLowerCase()}`}>{e.status}</span></td>
                      </tr>
                    ))}
                  </tbody>
                </table></div>
              </div>
            )}
          </section>
        </>
      ) : null}
    </div>
  );
}

function PartnerSettlementsView() {
  const { data, isLoading } = useQuery({
    queryKey: ['partner', 'settlements'],
    queryFn: () => partnersApi.settlements(),
  });
  const rows = data?.results ?? [];

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>Settlements</h1>
          <p className="panel-sub">Read-only record of commission payouts received by your school.</p>
        </div>
      </div>

      <section className="panel-card">
        {isLoading ? (
          <ChartSkeleton />
        ) : rows.length === 0 ? (
          <p className="panel-empty">No settlements recorded yet.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <div className="panel-table-wrap"><table className="panel-table">
              <thead>
                <tr>
                  <th>Settlement ID</th><th>Date</th><th>Period</th><th>Amount</th><th>Method</th><th>Reference</th><th>Status</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((s) => (
                  <tr key={s.id}>
                    <td>{s.settlement_number}</td>
                    <td>{s.payment_date}</td>
                    <td>{s.period_from} to {s.period_to}</td>
                    <td>{inrPaise(s.amount_paise)}</td>
                    <td>{s.payment_method}</td>
                    <td>{s.transaction_reference || '-'}</td>
                    <td><span className={`panel-badge ${s.status.toLowerCase()}`}>{s.status}</span></td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          </div>
        )}
      </section>
    </div>
  );
}

function PartnerReportsView({ filter }: { filter: ReturnType<typeof useDateFilter> }) {
  const [busyKey, setBusyKey] = useState<string>('');
  const [err, setErr] = useState<string>('');

  const REPORTS = [
    ['sales', 'Sales Summary Report'],
    ['products', 'Product-Wise Sales Report'],
    ['classes', 'Class-Wise Sales Report'],
    ['commission', 'Commission Statement'],
    ['settlements', 'Settlement History'],
  ] as const;

  const runDownload = async (reportType: string, fmt: 'pdf' | 'xlsx' | 'csv') => {
    const key = `${reportType}:${fmt}`;
    setBusyKey(key);
    setErr('');
    try {
      await partnersApi.downloadReport(
        { ...filter.params, report_type: reportType, format: fmt },
        `school-${reportType}.${fmt}`
      );
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Download failed.');
    } finally {
      setBusyKey('');
    }
  };

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>Reports &amp; Downloads</h1>
          <p className="panel-sub">Download PDF, Excel (.xlsx), or CSV statements matching your dashboard totals.</p>
        </div>
      </div>

      <DateRangeBar {...filter} />
      {err && <p className="panel-error" role="alert">{err}</p>}

      <section className="panel-card">
        <div className="panel-table-wrap"><table className="panel-table">
          <thead>
            <tr><th>Report</th><th>Formats</th></tr>
          </thead>
          <tbody>
            {REPORTS.map(([key, label]) => (
              <tr key={key}>
                <td><strong>{label}</strong></td>
                <td style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  {(['pdf', 'xlsx', 'csv'] as const).map((fmt) => (
                    <button
                      key={fmt}
                      type="button"
                      className="panel-btn"
                      disabled={busyKey === `${key}:${fmt}`}
                      onClick={() => void runDownload(key, fmt)}
                    >
                      {busyKey === `${key}:${fmt}` ? 'Preparing…' : fmt.toUpperCase()}
                    </button>
                  ))}
                </td>
              </tr>
            ))}
          </tbody>
        </table></div>
      </section>
    </div>
  );
}

function PartnerProfileView() {
  const { data, isLoading } = useQuery({
    queryKey: ['partner', 'profile'],
    queryFn: () => partnersApi.profile(),
  });

  if (isLoading) return <KpiSkeleton count={2} />;
  if (!data) return null;

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>School Profile</h1>
          <p className="panel-sub">{data.school.name} ({data.school.code})</p>
        </div>
      </div>

      <div className="panel-grid-2">
        <section className="panel-card">
          <h2>School Details</h2>
          <dl className="panel-dl">
            <div><dt>Name</dt><dd>{data.school.name}</dd></div>
            <div><dt>Code</dt><dd>{data.school.code}</dd></div>
            <div><dt>City</dt><dd>{data.school.city}, {data.school.state}</dd></div>
            <div><dt>Board</dt><dd>{data.school.board || '-'}</dd></div>
            <div><dt>Address</dt><dd>{data.school.address || '-'}</dd></div>
          </dl>
        </section>

        {data.account && (
          <section className="panel-card">
            <h2>Authorized Contact</h2>
            <dl className="panel-dl">
              <div><dt>Login ID</dt><dd>{data.account.username}</dd></div>
              <div><dt>Contact Person</dt><dd>{data.account.contact_person}</dd></div>
              <div><dt>Designation</dt><dd>{data.account.designation || '-'}</dd></div>
              <div><dt>Mobile</dt><dd>{data.account.mobile || '-'}</dd></div>
              <div><dt>Email</dt><dd>{data.account.email || '-'}</dd></div>
            </dl>
          </section>
        )}
      </div>
    </div>
  );
}

function PartnerChangePasswordView() {
  const [currentPw, setCurrentPw] = useState('');
  const [newPw, setNewPw] = useState('');
  const [confirmPw, setConfirmPw] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErr('');
    setMsg('');
    if (newPw.length < 8) {
      setErr('New password must be at least 8 characters.');
      return;
    }
    if (newPw !== confirmPw) {
      setErr('Passwords do not match.');
      return;
    }
    setBusy(true);
    try {
      const res = await partnersApi.changePassword(currentPw, newPw);
      localStorage.setItem('access', res.access);
      localStorage.setItem('refresh', res.refresh);
      setCurrentPw('');
      setNewPw('');
      setConfirmPw('');
      setMsg('Password updated successfully.');
      window.location.assign('/school/dashboard');
    } catch (e2) {
      setErr(e2 instanceof Error ? e2.message : 'Could not change password.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel-stack">
      <div className="panel-head">
        <div>
          <h1>Change Password</h1>
          <p className="panel-sub">Update your School Partner portal password.</p>
        </div>
      </div>

      <section className="panel-card" style={{ maxWidth: 480 }}>
        <form onSubmit={onSubmit} className="panel-stack">
          <label className="tp-field">
            <span>Current password</span>
            <input type="password" value={currentPw} onChange={(e) => setCurrentPw(e.target.value)} required />
          </label>
          <label className="tp-field">
            <span>New password</span>
            <input type="password" value={newPw} onChange={(e) => setNewPw(e.target.value)} minLength={8} required />
          </label>
          <label className="tp-field">
            <span>Confirm new password</span>
            <input type="password" value={confirmPw} onChange={(e) => setConfirmPw(e.target.value)} minLength={8} required />
          </label>
          {err && <p className="panel-error" role="alert">{err}</p>}
          {msg && <p role="status" style={{ color: 'var(--brand)' }}>{msg}</p>}
          <button type="submit" className="panel-btn panel-btn-primary" disabled={busy}>
            {busy ? 'Updating…' : 'Update password'}
          </button>
        </form>
      </section>
    </div>
  );
}
