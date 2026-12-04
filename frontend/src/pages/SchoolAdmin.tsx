import { PaymentsToCheck } from '../components/PaymentsToCheck';
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth';
import {
  api, download, money, money2, num, panel, relative,
  type Commission, type Dashboard, type ExportJob, type FilterOptions,
  type ImportJob, type PanelOrder, type PanelSchool, type PanelStudent, type PanelTeacher,
  type StudentOrders,
} from '../api';
import { ArrowRight, Overview as OverviewIcon, Package, Receipt, SchoolBuilding, User, Users, Download, Ruler } from '../components/ui/icons';
import { PanelShell, type PanelNavItem } from '../components/admin/PanelShell';
import { SizeChartImportCard } from '../components/admin/SizeChartImportCard';
import { SizeChartManager } from '../components/admin/SizeChartManager';
import { CHART_COLORS, ChartSkeleton, KpiSkeleton, LIVE, LiveStamp, OrdersStrip, RankList, TrendChart } from '../components/admin/charts';
import { ExchangeQueue } from '../components/admin/ExchangeQueue';
import './schoolAdmin.css';

/* ------------------------------------------------------------------ *
 * School scope
 * ------------------------------------------------------------------ */
type SchoolCtx = { schoolId: string | null; setSchoolId: (id: string) => void; schools: PanelSchool[] };
const SchoolContext = createContext<SchoolCtx>({ schoolId: null, setSchoolId: () => {}, schools: [] });
const useSchool = () => useContext(SchoolContext);

/* ------------------------------------------------------------------ *
 * Shell
 * ------------------------------------------------------------------ */
const NAV: (PanelNavItem & { roles?: string[] })[] = [
  { to: '', label: 'Overview', icon: OverviewIcon, end: true },
  { to: 'orders', label: 'Orders', icon: Receipt },
  { to: 'exchanges', label: 'Size Exchanges', icon: Ruler, roles: ['SCHOOL_ADMIN', 'BOSS', 'ADMIN'] },
  { to: 'students', label: 'Students', icon: User },
  { to: 'teachers', label: 'Teachers', icon: Users },
  { to: 'exports', label: 'Exports', icon: Download },
  { to: 'size-charts', label: 'Size charts', icon: Ruler, roles: ['SCHOOL_ADMIN', 'BOSS'] },
];

export default function SchoolAdmin() {
  const { user } = useAuth();
  const [schoolId, setSchoolId] = useState<string | null>(null);
  const { data, isPending, isError, refetch } = useQuery({ queryKey: ['panel-schools'], queryFn: () => panel.schools() });
  const schools = data?.results ?? [];
  const selectedSchoolId = schools.some((school) => school.id === schoolId) ? schoolId : schools[0]?.id ?? null;

  return (
    <SchoolContext.Provider value={{ schoolId: selectedSchoolId, setSchoolId, schools }}>
      <PanelShell
        base="/school"
        role="School Admin Portal"
        className="school-admin"
        context={
          schools.length > 1 && selectedSchoolId ? (
            <select aria-label="Select school" className="school-switch" value={selectedSchoolId} onChange={(e) => setSchoolId(e.target.value)}>
              {schools.map((s) => (
                <option key={s.id} value={s.id}>{s.name} · {s.code}</option>
              ))}
            </select>
          ) : schools.length === 1 ? (
            schools[0]?.name
          ) : null
        }
        nav={NAV.filter((n) => !n.roles || n.roles.includes(user?.role ?? ''))}
      >
        {selectedSchoolId ? (
          <Routes>
            <Route index element={<Overview />} />
            <Route path="orders" element={<Orders />} />
            <Route path="exchanges" element={<ExchangeQueue readOnly={true} schoolId={schoolId} />} />
            <Route path="students" element={<Students />} />
            <Route path="students/:id" element={<StudentDetail />} />
            <Route path="teachers" element={<Teachers />} />
            <Route path="exports" element={<Exports />} />
            <Route path="size-charts" element={<SizeCharts />} />
          </Routes>
        ) : isPending ? (
          <p role="status" className="empty">Loading your schools…</p>
        ) : isError ? (
          <div className="empty"><h3>Could not load your schools</h3><button type="button" className="link-button" onClick={() => void refetch()}>Try again</button></div>
        ) : (
          <div className="empty"><h3>No school in your scope</h3><p>Ask an admin to link your account to a school.</p></div>
        )}
      </PanelShell>
    </SchoolContext.Provider>
  );
}

const DATE_RANGES = [['7', '7 days'], ['30', '30 days'], ['90', '90 days'], ['365', '1 year']] as const;

/* ------------------------------------------------------------------ *
 * 1 + 7. Overview / dashboard
 * ------------------------------------------------------------------ */
function Overview() {
  const { schoolId, schools } = useSchool();
  const school = schools.find((item) => item.id === schoolId);
  const [range, setRange] = useState('30');
  const [custom, setCustom] = useState<{ from: string; to: string } | null>(null);

  const dates = useMemo(() => {
    const today = new Date();
    // Local calendar day: toISOString is UTC, a day behind in India before 05:30
    const iso = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    if (custom) return custom;
    const days = Number(range);
    const from = new Date(today);
    from.setDate(from.getDate() - (days - 1));
    return { from: iso(from), to: iso(today) };
  }, [range, custom]);

  const { data, isLoading, isError, isFetching, dataUpdatedAt, refetch } = useQuery({
    queryKey: ['panel-dashboard', schoolId, dates.from, dates.to],
    queryFn: () => panel.dashboard(schoolId!, dates.from, dates.to),
    enabled: !!schoolId,
    ...LIVE,
  });

  return (
    <div className="school-overview">
      <header className="school-overview-header">
        <div className="school-overview-title">
          <span className="school-overview-symbol"><SchoolBuilding width={24} height={24} aria-hidden="true" /></span>
          <div>
            <h1>{school?.name ?? 'School overview'}</h1>
            {school && <p>{[school.city_name, school.code].filter(Boolean).join(' · ')}</p>}
          </div>
        </div>
        <nav className="school-quick-links" aria-label="School shortcuts">
          <Link to="orders"><Receipt width={16} height={16} aria-hidden="true" /> Orders</Link>
          <Link to="students"><Users width={16} height={16} aria-hidden="true" /> Student roster</Link>
        </nav>
      </header>

      {data && data.pending_students > 0 && (
        <Link to="students?pending=1" className="school-approval">
          <User width={19} height={19} aria-hidden="true" />
          <span><strong>{num(data.pending_students)}</strong> student{data.pending_students === 1 ? '' : 's'} waiting for approval</span>
          <strong>Review</strong><ArrowRight width={16} height={16} aria-hidden="true" />
        </Link>
      )}

      <div className="school-report-toolbar">
        <div>
          <h2>Sales overview</h2>
          {dataUpdatedAt > 0 && <LiveStamp updatedAt={dataUpdatedAt} fetching={isFetching} onRefresh={() => void refetch()} />}
        </div>
        <div className="school-report-controls">
          <div className="school-range-presets" role="group" aria-label="Sales date range">
            {DATE_RANGES.map(([value, label]) => (
              <button key={value} type="button" aria-pressed={!custom && range === value}
                onClick={() => { setRange(value); setCustom(null); }}>{label}</button>
            ))}
          </div>
          <details className="school-date-range">
            <summary>{custom ? 'Custom range' : 'Choose dates'}</summary>
            <div className="school-date-fields">
              <label>From<input type="date" value={dates.from} max={dates.to}
                onChange={(e) => { if (e.target.value && e.target.value <= dates.to) setCustom({ from: e.target.value, to: dates.to }); }} /></label>
              <label>Through<input type="date" value={dates.to} min={dates.from}
                onChange={(e) => { if (e.target.value && e.target.value >= dates.from) setCustom({ from: dates.from, to: e.target.value }); }} /></label>
            </div>
          </details>
        </div>
      </div>

      {isError && <div role="alert" className="empty"><h3>Could not load sales data</h3><button type="button" className="link-button" onClick={() => void refetch()}>Try again</button></div>}
      {isLoading && !data && (
        <>
          <section className="school-metrics"><KpiSkeleton count={3} /></section>
          <section className="card"><ChartSkeleton height={240} /></section>
        </>
      )}
      {data && <DashboardBody data={data} />}
    </div>
  );
}

function DashboardBody({ data }: { data: Dashboard }) {
  const hasSales = Number(data.totals.gross_sales) > 0;
  const bucket = data.daily[0]?.bucket ?? 'day';
  const busyDays = data.daily.filter((d) => Number(d.gross_sales) > 0).length;
  return (
    <>
      <section className="school-metrics" aria-label="Sales totals">
        <StatCard
          label="Gross sales"
          value={money(data.totals.gross_sales)}
          hint={data.totals.margin !== undefined ? `${money(data.totals.margin)} margin on ${money(data.totals.cost)} cost` : `${num(data.days)} day${data.days === 1 ? '' : 's'} in this period`}
          icon={OverviewIcon}
          accent
        />
        <StatCard label="Orders" icon={Receipt} value={num(data.totals.orders)} hint={data.totals.orders ? `${money(data.totals.average_order_value)} average order` : 'No orders in this period'} />
        <StatCard label="Units sold" icon={Package} value={num(data.totals.units)} />
      </section>

      <section className="card school-sales-chart">
        <div className="card-head">
          <h2>Gross sales {bucket === 'day' ? 'by day' : bucket === 'week' ? 'by week' : 'by month'}</h2>
          <span className="pill">{busyDays} {bucket}{busyDays === 1 ? '' : 's'} with sales</span>
        </div>
        {hasSales ? (
          <>
            <div className="chart-body">
              <TrendChart
                data={data.daily}
                bucket={bucket}
                series={[{ key: 'gross_sales', name: 'Gross sales', color: CHART_COLORS[0] }]}
                extra={(p) => <span>Orders<em>{num(Number(p.orders))}</em></span>}
              />
            </div>
            <div className="chart-body">
              <p className="chart-sub">Orders</p>
              <OrdersStrip data={data.daily} bucket={bucket} />
            </div>
          </>
        ) : (
          <p className="chart-empty">Nothing sold in these dates yet. The chart fills in as orders come in.</p>
        )}
      </section>

      <div className="panel-grid">
        <section className="card">
          <div className="card-head">
            <h2>Sales by category</h2>
          </div>
          <RankList
            empty="No sales in these dates."
            rows={data.categories.map((c) => ({
              key: String(c.category_id),
              label: c.category,
              sub: `${num(c.orders)} orders, ${num(c.units)} units, ${Number(c.share_pct) < 1 && Number(c.gross_sales) > 0 ? 'under 1' : Math.round(Number(c.share_pct))}% of sales`,
              value: Number(c.gross_sales),
              display: money(c.gross_sales),
            }))}
          />
          {hasSales && <p className="fine pad-tight">An order with items in two categories counts once in each, so category orders can add up to more than the total.</p>}
        </section>

        <section className="card">
          <div className="card-head"><h2>Commission</h2></div>
          <CommissionCard commission={data.commission} />
        </section>
      </div>

    </>
  );
}

function StatCard({ label, value, hint, accent, icon: Icon }: {
  label: string; value: string; hint?: string; accent?: boolean; icon?: typeof OverviewIcon;
}) {
  return (
    <div className={Icon ? `stat school-metric${accent ? ' is-primary' : ''}` : (accent ? 'stat accent' : 'stat')}>
      {Icon ? (
        <div className="school-metric-label"><span>{label}</span><Icon width={19} height={19} aria-hidden="true" /></div>
      ) : <span>{label}</span>}
      <strong>{value}</strong>
      {hint && <small>{hint}</small>}
    </div>
  );
}

function CommissionCard({ commission }: { commission: Commission }) {
  if (!commission.rate_set) {
    return (
      <div className="commission empty-rate">
        <div className="rate-badge muted-badge">Rate not set</div>
        <dl>
          <div><dt>Gross sales (basis)</dt><dd>{money2(commission.gross_sales)}</dd></div>
          <div><dt>Commission rate</dt><dd className="muted">Not set on this school</dd></div>
          <div><dt>Commission</dt><dd className="muted">-</dd></div>
        </dl>
        <p className="fine">{commission.note}</p>
      </div>
    );
  }
  return (
    <div className="commission">
      <div className="rate-badge">{commission.rate_display}</div>
      <dl>
        <div><dt>Gross sales (basis)</dt><dd>{money2(commission.gross_sales)}</dd></div>
        <div><dt>Commission rate</dt><dd>{commission.rate_display}</dd></div>
        <div><dt>Commission ({commission.currency})</dt><dd className="big">{money2(commission.commission_amount)}</dd></div>
      </dl>

    </div>
  );
}

/* ------------------------------------------------------------------ *
 * 2. Orders table
 * ------------------------------------------------------------------ */
function Orders() {
  const [showPayments, setShowPayments] = useState(false);
  const { schoolId } = useSchool();
  const { data: filters } = useQuery({ queryKey: ['panel-filters', schoolId], queryFn: () => panel.filters(schoolId!), enabled: !!schoolId });
  const [f, setF] = useState<Record<string, string>>({});
  const set = (k: string, v: string) => setF((prev) => ({ ...prev, [k]: v }));

  const path = `/panel/orders/?${new URLSearchParams({ school: schoolId!, ...clean(f) })}`;
  const orders = useInfiniteQuery({
    queryKey: ['panel-orders', schoolId, f],
    queryFn: ({ pageParam }) => api<{ next: string | null; previous: string | null; results: PanelOrder[] }>(pageParam ?? path),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => relative(last.next),
    enabled: !!schoolId,
  });
  const rows = orders.data?.pages.flatMap((p) => p.results) ?? [];

  return (
    <>
      <PaymentsToCheck school={schoolId || undefined} open={showPayments} onToggle={() => setShowPayments(value => !value)} />
      {!showPayments && <>
      <div className="page-head">
        <div>
          <div className="eyebrow">ORDERS</div>
          <h1>Every order for this school</h1>
          <p className="muted">50 rows at a time, newest first. Load more to keep going.</p>
        </div>
        <ExportButton filters={f} />
      </div>

      <section className="card">
        <div className="filters">
          <label>Class
            <select value={f.class_name ?? ''} onChange={(e) => set('class_name', e.target.value)}>
              <option value="">All classes</option>
              {(filters?.classes ?? []).map((c) => <option key={c} value={c}>Class {c}</option>)}
            </select>
          </label>
          <label>Category
            <select value={f.category ?? ''} onChange={(e) => set('category', e.target.value)}>
              <option value="">All categories</option>
              {(filters?.categories ?? []).map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
            </select>
          </label>
          <label>Placed by
            <select value={f.placed_by_role ?? ''} onChange={(e) => set('placed_by_role', e.target.value)}>
              <option value="">Anyone</option>
              {(filters?.placed_by_roles ?? []).map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
            </select>
          </label>
          <label>Status
            <select value={f.status ?? ''} onChange={(e) => set('status', e.target.value)}>
              <option value="">Any status</option>
              {(filters?.statuses ?? []).map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
            </select>
          </label>
          <label>From<input type="date" value={f.date_from ?? ''} onChange={(e) => set('date_from', e.target.value)} /></label>
          <label>To<input type="date" value={f.date_to ?? ''} onChange={(e) => set('date_to', e.target.value)} /></label>
          <button className="link-button" onClick={() => setF({})}>Reset</button>
        </div>

        {orders.isLoading && <div className="empty slim"><h3>Loading orders…</h3></div>}
        {orders.isError && <div className="empty slim"><h3>Could not load orders</h3></div>}
        {!orders.isLoading && rows.length === 0 && <div className="empty slim"><h3>No orders match these filters</h3><p>Try widening the date range.</p></div>}

        {rows.length > 0 && (
          <div className="table-scroll">
            <table className="data">
              <thead>
                <tr>
                  <th>Order</th><th>Date</th><th>Student</th><th>Class</th>
                  <th>Items</th><th className="r">Units</th><th className="r">Amount</th>
                  <th>Status</th><th>Placed by</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((o) => <OrderRow key={o.id} order={o} />)}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="load-more">
        {orders.hasNextPage ? (
          <button className="secondary" disabled={orders.isFetchingNextPage} onClick={() => orders.fetchNextPage()}>
            {orders.isFetchingNextPage ? 'Loading…' : 'Load more orders'}
          </button>
        ) : (
          rows.length > 0 && <span className="fine">Showing all {rows.length} loaded row{rows.length === 1 ? '' : 's'} for these filters.</span>
        )}
      </div>
      </>}
    </>
  );
}

function OrderRow({ order }: { order: PanelOrder }) {
  const extra = order.item_count - order.items.length;
  return (
    <tr>
      <td className="mono">{order.order_number}</td>
      <td>{new Date(order.created_at).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' })}</td>
      <td>
        <Link to={`/school/students/${order.student}`} className="cell-link">{order.student_name}</Link>
        <small className="gr">{order.student_gr}</small>
      </td>
      <td>{order.student_class}{order.student_section ? ` ${order.student_section}` : ''}</td>
      <td className="items-cell">
        {order.items.map((it, i) => (
          <span key={i} className="item-line">
            {it.quantity}× {it.product}{it.variant ? ` · ${it.variant}` : ''}
            {it.has_customisation && (
              <small style={{ display: 'block', color: '#2a6a4e', fontWeight: 600, fontSize: '11px' }}>
                {it.customisation_summary || 'Customised'}
              </small>
            )}
          </span>
        ))}
        {extra > 0 && <small className="gr">+{extra} more</small>}
      </td>
      <td className="r">{num(order.units)}</td>
      <td className="r">{money2(order.amount)}</td>
      <td>
        <span className={`badge s-${order.status.toLowerCase()}`}>{order.status.replace('_', ' ').toLowerCase()}</span>
        <small className="gr">{order.payment_method} | {order.payment_view.state.replace(/_/g, ' ')}</small>
      </td>
      <td>
        {order.placed_by_name || '-'}
        <small className="gr">{order.placed_by_role_label}</small>
      </td>
    </tr>
  );
}

/* ------------------------------------------------------------------ *
 * 4. Export button + background job polling
 * ------------------------------------------------------------------ */
function ExportButton({ filters }: { filters: Record<string, string> }) {
  const { schoolId } = useSchool();
  const [jobId, setJobId] = useState<string | null>(null);
  const navigate = useNavigate();
  const request = useMutation({ mutationFn: () => panel.requestExport(schoolId!, 'ORDERS', clean(filters)), onSuccess: (j) => setJobId(j.id) });

  const job = useQuery({
    queryKey: ['panel-export', jobId],
    queryFn: () => panel.exportJob(schoolId!, jobId!),
    enabled: !!jobId && !!schoolId,
    refetchInterval: (q) => (q.state.data && ['QUEUED', 'RUNNING'].includes(q.state.data.status) ? 1500 : false),
  });

  const status = job.data?.status;
  return (
    <div className="export-cta">
      <button className="primary" disabled={request.isPending} onClick={() => request.mutate()}>
        {request.isPending ? 'Queueing…' : 'Export to Excel'}
      </button>
      {job.data && (
        <div className="job-line">
          {status === 'READY' && job.data.download_url ? (
            <>
              <span className="badge s-ready">ready</span>
              <button className="link-button" onClick={() => download(job.data!.download_url!, job.data!.filename)}>
                Download {num(job.data.row_count)} rows ⤓
              </button>
              <button className="link-button" onClick={() => navigate('/school/exports')}>All exports</button>
            </>
          ) : status === 'FAILED' ? (
            <span className="badge s-failed">{job.data.error_message || 'Export failed'}</span>
          ) : (
            <>
              <span className="progress"><i style={{ width: `${job.data.progress}%` }} /></span>
              <span className="fine">{job.data.status_display}… no email is sent, just wait here.</span>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ *
 * 5. Students
 * ------------------------------------------------------------------ */
function Students() {
  const { schoolId } = useSchool();
  const [search, setSearch] = useState('');
  const [term, setTerm] = useState('');
  const [classFilter, setClassFilter] = useState('');
  const { search: locationSearch } = useLocation();
  const [pending, setPending] = useState(locationSearch.includes('pending=1'));
  const [editing, setEditing] = useState<PanelStudent | null>(null);
  const [adding, setAdding] = useState(false);
  const queryClient = useQueryClient();

  useEffect(() => {
    const t = setTimeout(() => setTerm(search), 300);
    return () => clearTimeout(t);
  }, [search]);

  const { data: filters } = useQuery({ queryKey: ['panel-filters', schoolId], queryFn: () => panel.filters(schoolId!), enabled: !!schoolId });
  const params: Record<string, string> = {};
  if (term) params.search = term;
  if (classFilter) params.class_name = classFilter;
  if (pending) params.pending = '1';
  const path = `/panel/students/?${new URLSearchParams({ school: schoolId!, ...params })}`;

  const students = useInfiniteQuery({
    queryKey: ['panel-students', schoolId, params],
    queryFn: ({ pageParam }) => api<{ next: string | null; previous: string | null; results: PanelStudent[] }>(pageParam ?? path),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => relative(last.next),
    enabled: !!schoolId,
  });
  const rows = students.data?.pages.flatMap((p) => p.results) ?? [];
  const invalidate = () => { queryClient.invalidateQueries({ queryKey: ['panel-students'] }); queryClient.invalidateQueries({ queryKey: ['panel-dashboard'] }); };

  const approve = useMutation({ mutationFn: (s: PanelStudent) => panel.approveStudent(schoolId!, s.id), onSuccess: invalidate });

  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">STUDENTS</div>
          <h1>Roster</h1>
          <p className="muted">Search, edit, approve parent-added children and bulk import.</p>
        </div>
        <button className="primary" onClick={() => setAdding(true)}>+ Add student</button>
      </div>

      <StudentImportCard schoolId={schoolId} onDone={invalidate} />

      <section className="card">
        <div className="filters">
          <div className="search">
            <span>⌕</span>
            <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search by name or GR number" />
          </div>
          <label>Class
            <select value={classFilter} onChange={(e) => setClassFilter(e.target.value)}>
              <option value="">All classes</option>
              {(filters?.classes ?? []).map((c) => <option key={c} value={c}>Class {c}</option>)}
            </select>
          </label>
          <label className="check">
            <input type="checkbox" checked={pending} onChange={(e) => setPending(e.target.checked)} />
            Pending approval only
          </label>
        </div>

        {students.isLoading && <div className="empty slim"><h3>Loading students…</h3></div>}
        {students.isError && <div className="empty slim"><h3>Could not load the roster</h3></div>}
        {!students.isLoading && rows.length === 0 && <div className="empty slim"><h3>No students match</h3></div>}

        {rows.length > 0 && (
          <div className="table-scroll">
            <table className="data">
              <thead>
                <tr>
                  <th>Student</th><th>GR number</th><th>Class</th><th>Parent</th><th>Status</th><th className="r">Actions</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((s) => (
                  <tr key={s.id}>
                    <td><Link to={`/school/students/${s.id}`} className="cell-link">{s.name}</Link></td>
                    <td className="mono">{s.gr_number}</td>
                    <td>{s.class_name}{s.section ? ` ${s.section}` : ''}</td>
                    <td>{s.parent_name || <span className="muted">No parent linked</span>}<small className="gr">{s.parent_phone || ''}</small></td>
                    <td>{s.approval_status === 'PENDING'
                      ? <span className="badge s-pending">pending approval</span>
                      : <span className="badge s-approved">approved</span>}</td>
                    <td className="r actions">
                      {s.approval_status === 'PENDING' && (
                        <button className="link-button" disabled={approve.isPending} onClick={() => approve.mutate(s)}>Approve</button>
                      )}
                      <Link className="link-button" to={`/school/students/${s.id}`}>Orders</Link>
                      <button className="link-button" onClick={() => setEditing(s)}>Edit</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="load-more">
        {students.hasNextPage ? (
          <button className="secondary" disabled={students.isFetchingNextPage} onClick={() => students.fetchNextPage()}>
            {students.isFetchingNextPage ? 'Loading…' : 'Load more students'}
          </button>
        ) : (
          rows.length > 0 && <span className="fine">End of the list: {rows.length} loaded.</span>
        )}
      </div>

      {(adding || editing) && (
        <StudentForm
          schoolId={schoolId!}
          student={editing}
          onClose={() => { setAdding(false); setEditing(null); }}
          onSaved={() => { setAdding(false); setEditing(null); invalidate(); }}
        />
      )}
    </>
  );
}

function StudentForm({ schoolId, student, onClose, onSaved }: { schoolId: string; student: PanelStudent | null; onClose: () => void; onSaved: () => void }) {
  const [form, setForm] = useState({
    name: student?.name ?? '',
    gr_number: student?.gr_number ?? '',
    class_name: student?.class_name ?? '',
    section: student?.section ?? '',
    gender: student?.gender ?? 'MALE',
    date_of_birth: student?.date_of_birth ?? '',
  });
  const [error, setError] = useState('');
  const save = useMutation({
    mutationFn: () => (student
      ? panel.editStudent(schoolId, student.id, { ...form, school: schoolId })
      : panel.addStudent(schoolId, { ...form, school: schoolId })),
    onSuccess: onSaved,
    onError: (e: Error) => setError(e.message),
  });
  return (
    <Modal title={student ? `Edit ${student.name}` : 'Add a student'} onClose={onClose}>
      <form className="form-card" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <label>Full name<input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required /></label>
        <label>GR number<input value={form.gr_number} onChange={(e) => setForm({ ...form, gr_number: e.target.value })} required /></label>
        <div className="form-row">
          <label>Class<input value={form.class_name} onChange={(e) => setForm({ ...form, class_name: e.target.value })} required /></label>
          <label>Section<input value={form.section} onChange={(e) => setForm({ ...form, section: e.target.value })} required /></label>
        </div>
        <label>Gender
          <select value={form.gender} onChange={(e) => setForm({ ...form, gender: e.target.value })}>
            <option value="MALE">Male</option><option value="FEMALE">Female</option><option value="OTHER">Other</option>
          </select>
        </label>
        <label>Date of birth<input type="date" value={form.date_of_birth ?? ''} onChange={(e) => setForm({ ...form, date_of_birth: e.target.value })} /></label>
        {error && <div className="error">{error}</div>}
        <div className="modal-actions">
          <button type="button" className="secondary" onClick={onClose}>Cancel</button>
          <button className="primary" disabled={save.isPending}>{save.isPending ? 'Saving…' : 'Save student'}</button>
        </div>
      </form>
    </Modal>
  );
}

/* ------------------------------------------------------------------ *
 * 5b. Bulk import (upload -> preview -> confirm)
 * ------------------------------------------------------------------ */
function StudentImportCard({ schoolId, onDone }: { schoolId: string | null; onDone: () => void }) {
  const [jobId, setJobId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  // Yearly upload: when this file is the school's complete list, students not in it are marked as left
  const [completeList, setCompleteList] = useState(false);
  const confirm = useMutation({ mutationFn: (id: string) => panel.confirmImport(schoolId!, id, completeList) });

  const job = useQuery({
    queryKey: ['panel-import', jobId],
    queryFn: () => panel.importJob(schoolId!, jobId!),
    enabled: !!jobId && !!schoolId,
    refetchInterval: (q) => (q.state.data && ['PENDING', 'VALIDATING', 'IMPORTING'].includes(q.state.data.status) ? 1500 : false),
  });
  const data = job.data;
  const preview = (data?.preview ?? {}) as {
    errors?: { row: number; name?: string; errors?: Record<string, string> }[];
    duplicates?: { row: number; name?: string; gr_number?: string }[];
    valid?: unknown[];
    summary?: { new: number; updated: number; not_in_file: number; parent_phones: number; parent_phones_ignored: number };
  };
  const summary = preview.summary;
  const result = (data?.result ?? {}) as { inserted?: number; updated?: number; marked_left?: number; parents_linked?: number };
  const announced = useRef(false);
  useEffect(() => {
    if (data?.status === 'COMPLETED' && !announced.current) {
      announced.current = true;
      onDone();
    }
  }, [data?.status, onDone]);

  async function pick(file: File | undefined) {
    if (!file || !schoolId) return;
    setBusy(true); setError(''); setJobId(null);
    try { const j = await panel.uploadImport(schoolId, file); setJobId(j.id); }
    catch (e) { setError(e instanceof Error ? e.message : 'Upload failed'); }
    finally { setBusy(false); }
  }

  return (
    <section className="card import-panel">
      <div className="card-head">
        <h2>Bulk import from Excel</h2>
        <div className="row-gap">
          {schoolId && <button className="link-button" onClick={() => download(panel.importTemplateUrl(schoolId, 'xlsx'), 'student-import-template.xlsx')}>Template (.xlsx)</button>}
          {schoolId && <button className="link-button" onClick={() => download(panel.importTemplateUrl(schoolId, 'csv'), 'student-import-template.csv')}>Template (.csv)</button>}
        </div>
      </div>
      <p className="muted pad-tight">
        Upload the roster, check the preview, then confirm. Nothing changes until you confirm. Students already on the roster are updated (class, section, name), so the
        yearly list promotes everyone. Add an optional <b>parent_phone</b> column and parents who sign in with that number see their child without filling anything.
      </p>
      <div className="row-gap wrap">
        <label className="secondary file">
          {busy ? 'Uploading…' : 'Choose file'}
          <input type="file" accept=".xlsx,.xls,.csv" hidden disabled={busy} onChange={(e) => pick(e.target.files?.[0])} />
        </label>
        {data && data.status === 'PREVIEW_READY' && (
          <button className="secondary" disabled={confirm.isPending} onClick={() => confirm.mutateAsync(data.id).then(() => { void job.refetch(); onDone?.(); })}>
            Save {data.valid_count} student{data.valid_count === 1 ? '' : 's'}
          </button>
        )}
        {data && (data.error_count > 0 || data.duplicate_count > 0) && (
          <button className="link-button" onClick={() => download(panel.importReportUrl(schoolId!, data.id), `import-${data.id}-report.csv`)}>Download rejected rows</button>
        )}
      </div>
      {error && <div className="error">{error}</div>}
      {data && (
        <div className="import-status">
          <div className="job-line">
            <span className={`badge s-${data.status.toLowerCase()}`}>{data.status.replace('_', ' ').toLowerCase()}</span>
            <span className="progress"><i style={{ width: `${data.progress}%` }} /></span>
          </div>
          <div className="stat-grid four">
            <StatCard label="ROWS" value={num(data.total_rows)} />
            <StatCard label="NEW" value={num(summary?.new ?? data.valid_count)} />
            <StatCard label="UPDATED" value={num(summary?.updated ?? 0)} />
            <StatCard label="ERRORS" value={num(data.error_count)} />
          </div>
          {data.status === 'PREVIEW_READY' && summary && (
            <div className="preview-list is-plan">
              <b>What will happen</b>
              <small>{num(summary.new)} new students added · {num(summary.updated)} existing students updated to their new class and section</small>
              {summary.parent_phones > 0 && (
                <small>
                  {num(summary.parent_phones)} parent phone numbers saved
                  {summary.parent_phones_ignored > 0 ? ` · ${num(summary.parent_phones_ignored)} not valid mobile numbers, left out` : ''}
                </small>
              )}
              {summary.not_in_file > 0 && (
                <label className="check">
                  <input type="checkbox" checked={completeList} onChange={(e) => setCompleteList(e.target.checked)} />
                  This is our complete student list. Mark the {num(summary.not_in_file)} students not in it as left school (their past orders are kept).
                </label>
              )}
            </div>
          )}
          {data.status === 'COMPLETED' && (
            <p className="ok-line">
              Added {num(result.inserted ?? 0)}, updated {num(result.updated ?? 0)}
              {result.marked_left ? `, marked ${num(result.marked_left)} as left school` : ''}
              {result.parents_linked ? `, linked ${num(result.parents_linked)} to parent accounts` : ''}.
            </p>
          )}
          {!!preview.errors?.length && (
            <div className="preview-list">
              <b>Rows with problems</b>
              {preview.errors.slice(0, 5).map((row, i) => (
                <small key={i}>Row {row.row}: {Object.values(row.errors ?? {}).join(', ') || 'invalid row'}</small>
              ))}
            </div>
          )}
          {!!preview.duplicates?.length && (
            <div className="preview-list">
              <b>GR number repeated in the file (only the first row is used)</b>
              {preview.duplicates.slice(0, 5).map((row, i) => <small key={i}>Row {row.row}: {row.name} · {row.gr_number}</small>)}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
/* ------------------------------------------------------------------ *
 * 5c. Size charts (cm), used to suggest sizes to parents
 * ------------------------------------------------------------------ */
function SizeCharts() {
  const { schoolId, schools } = useSchool();
  const school = schools.find((s) => s.id === schoolId);
  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">SIZE CHARTS</div>
          <h1>Size charts</h1>
          <p className="muted">Body measurements for each size. Parents type their child&apos;s height and weight and the shop suggests a size from these.</p>
        </div>
      </div>
      {schoolId && <SizeChartImportCard key={schoolId} scope={schoolId} scopeName={school?.code ?? 'school'} />}
      {schoolId && <SizeChartManager key={`m-${schoolId}`} scope={schoolId} scopeName={school?.code ?? 'school'} />}
    </>
  );
}

/* ------------------------------------------------------------------ *
 * 3. Per-student view
 * ------------------------------------------------------------------ */
function StudentDetail() {
  const { id = '' } = useParams();
  const { schoolId } = useSchool();
  const [year, setYear] = useState(String(currentAcademicYear()));

  // Cursor pagination: the first page also carries the child's totals.
  const path = `/panel/students/${id}/orders/?${new URLSearchParams({ school: schoolId!, year })}`;
  const query = useInfiniteQuery({
    queryKey: ['panel-student-orders', schoolId, id, year],
    queryFn: ({ pageParam }) => api<StudentOrders>(pageParam ?? path),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => relative(last.next),
    enabled: !!schoolId && !!id,
  });
  const data = query.data?.pages[0];
  const rows = query.data?.pages.flatMap((page) => page.results) ?? [];

  return (
    <>
      <Link to="/school/students" className="back">← Roster</Link>
      {query.isError && <div className="empty"><h3>Could not load this student</h3></div>}
      {query.isLoading && !data && <div className="empty"><h3>Loading orders…</h3></div>}
      {data && (
        <>
          <div className="page-head">
            <div>
              <div className="eyebrow">PER-STUDENT VIEW</div>
              <h1>{data.student.name}</h1>
              <p className="muted">
                {data.student.gr_number} · Class {data.student.class_name}
                {data.student.section ? ` ${data.student.section}` : ''} · {data.date_from} → {data.date_to}
              </p>
            </div>
            <select value={year} onChange={(e) => setYear(e.target.value)}>
              {[0, 1, 2].map((offset) => {
                const y = currentAcademicYear() - offset;
                return <option key={y} value={String(y)}>{y}–{String(y + 1).slice(2)}</option>;
              })}
            </select>
          </div>
          <section className="stat-grid three">
            <StatCard label="ORDERS" value={num(data.totals.orders)} hint={`academic year ${year}`} />
            <StatCard label="UNITS" value={num(data.totals.units)} hint="items bought" />
            <StatCard label="GROSS SALES" value={money(data.totals.gross_sales)} accent />
          </section>
          <section className="card">
            <div className="card-head">
              <h2>Orders</h2>
              <span className="pill">{rows.length} of {num(data.totals.orders)}</span>
            </div>
            {rows.length === 0 ? (
              <div className="empty slim"><h3>No orders in this year</h3></div>
            ) : (
              <div className="table-scroll">
                <table className="data">
                  <thead>
                    <tr><th>Order</th><th>Date</th><th>Items</th><th className="r">Units</th><th className="r">Amount</th><th>Status</th><th>Placed by</th></tr>
                  </thead>
                  <tbody>{rows.map((o) => <OrderRow key={o.id} order={o} />)}</tbody>
                </table>
              </div>
            )}
          </section>
          <div className="load-more">
            {query.hasNextPage ? (
              <button className="secondary" disabled={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>
                {query.isFetchingNextPage ? 'Loading…' : 'Load more orders'}
              </button>
            ) : (
              rows.length > 0 && <span className="fine">All {num(data.totals.orders)} orders for this child are loaded.</span>
            )}
          </div>
        </>
      )}
    </>
  );
}

function currentAcademicYear() {
  const now = new Date();
  return now.getMonth() >= 3 ? now.getFullYear() : now.getFullYear() - 1;
}

/* ------------------------------------------------------------------ *
 * 6. Teachers
 * ------------------------------------------------------------------ */
function Teachers() {
  const { schoolId } = useSchool();
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [created, setCreated] = useState<PanelTeacher | null>(null);
  const { data, isLoading } = useQuery({ queryKey: ['panel-teachers', schoolId], queryFn: () => panel.teachers(schoolId!), enabled: !!schoolId });
  const toggle = useMutation({
    mutationFn: ({ t, active }: { t: PanelTeacher; active: boolean }) => panel.setTeacherActive(schoolId!, t.id, active),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['panel-teachers'] }),
  });
  const rows = data?.results ?? [];

  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">STAFF</div>
          <h1>Teacher logins</h1>
          <p className="muted">Create accounts for your school and deactivate leavers without losing their order history.</p>
        </div>
        <button className="primary" onClick={() => setAdding(true)}>+ Add teacher</button>
      </div>

      {created && (
        <div className="notice credentials">
          <b>{created.username} created.</b> Temporary password <code>{created.temporary_password}</code>. Share it once; it is not shown again.
          <button className="link-button" onClick={() => setCreated(null)}>Dismiss</button>
        </div>
      )}

      <section className="card">
        {isLoading && <div className="empty slim"><h3>Loading teachers…</h3></div>}
        {!isLoading && rows.length === 0 && <div className="empty slim"><h3>No teacher accounts yet</h3><p>Add one so teachers can order on behalf of students.</p></div>}
        {rows.length > 0 && (
          <div className="table-scroll">
            <table className="data">
              <thead>
                <tr><th>Name</th><th>Username</th><th>Contact</th><th>Status</th><th className="r">Actions</th></tr>
              </thead>
              <tbody>
                {rows.map((t) => (
                  <tr key={t.id} className={t.is_active ? '' : 'row-muted'}>
                    <td>{[t.first_name, t.last_name].filter(Boolean).join(' ') || '-'}</td>
                    <td className="mono">{t.username}</td>
                    <td>{t.email || '-'}<small className="gr">{t.phone || ''}</small></td>
                    <td>{t.is_active
                      ? <span className="badge s-approved">{t.must_change_password ? 'must set password' : 'active'}</span>
                      : <span className="badge s-failed">deactivated</span>}</td>
                    <td className="r actions">
                      <button className="link-button" disabled={toggle.isPending} onClick={() => toggle.mutate({ t, active: !t.is_active })}>
                        {t.is_active ? 'Deactivate' : 'Activate'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {adding && (
        <Modal title="Add a teacher" onClose={() => setAdding(false)}>
          <TeacherForm
            schoolId={schoolId!}
            onCreated={(t) => { setCreated(t); setAdding(false); queryClient.invalidateQueries({ queryKey: ['panel-teachers'] }); }}
          />
        </Modal>
      )}
    </>
  );
}

function TeacherForm({ schoolId, onCreated }: { schoolId: string; onCreated: (t: PanelTeacher) => void }) {
  const [form, setForm] = useState({ first_name: '', last_name: '', email: '', phone: '', password: '' });
  const [error, setError] = useState('');
  const create = useMutation({
    mutationFn: () => panel.addTeacher(schoolId, form),
    onSuccess: onCreated,
    onError: (e: Error) => setError(e.message),
  });
  return (
    <form className="form-card" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
      <div className="form-row">
        <label>First name<input value={form.first_name} onChange={(e) => setForm({ ...form, first_name: e.target.value })} required /></label>
        <label>Last name<input value={form.last_name} onChange={(e) => setForm({ ...form, last_name: e.target.value })} /></label>
      </div>
      <label>Email<input type="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} /></label>
      <label>Phone<input value={form.phone} onChange={(e) => setForm({ ...form, phone: e.target.value })} /></label>
      <label>Password (optional, we generate one)
        <input value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} placeholder="min 8 characters" />
      </label>
      {error && <div className="error">{error}</div>}
      <button className="primary full" disabled={create.isPending}>{create.isPending ? 'Creating…' : 'Create teacher login'}</button>
    </form>
  );
}

/* ------------------------------------------------------------------ *
 * 4b. Exports list
 * ------------------------------------------------------------------ */
function Exports() {
  const { schoolId } = useSchool();
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery({
    queryKey: ['panel-exports', schoolId],
    queryFn: () => panel.exports(schoolId!),
    enabled: !!schoolId,
    refetchInterval: (q) => (q.state.data?.results.some((j) => ['QUEUED', 'RUNNING'].includes(j.status)) ? 2000 : false),
  });
  const remove = useMutation({
    mutationFn: (id: string) => panel.deleteExport(schoolId!, id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['panel-exports'] }),
  });
  const jobs = data?.results ?? [];

  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">EXPORTS</div>
          <h1>Excel exports</h1>
          <p className="muted">Files are built by a background worker in streaming mode. Nothing is generated inside a page request.</p>
        </div>
        <button className="secondary" onClick={() => queryClient.invalidateQueries({ queryKey: ['panel-exports'] })}>Refresh</button>
      </div>

      <section className="card">
        {isLoading && <div className="empty slim"><h3>Loading exports…</h3></div>}
        {!isLoading && jobs.length === 0 && <div className="empty slim"><h3>No exports yet</h3><p>Use “Export to Excel” on the Orders page.</p></div>}
        {jobs.length > 0 && (
          <div className="table-scroll">
            <table className="data">
              <thead>
                <tr><th>File</th><th>Report</th><th>Status</th><th className="r">Rows</th><th>Requested</th><th className="r">Actions</th></tr>
              </thead>
              <tbody>
                {jobs.map((j) => <ExportRow key={j.id} job={j} onDelete={() => remove.mutate(j.id)} />)}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}

function ExportRow({ job, onDelete }: { job: ExportJob; onDelete: () => void }) {
  const running = ['QUEUED', 'RUNNING'].includes(job.status);
  return (
    <tr>
      <td className="mono">{job.filename}</td>
      <td>{job.job_type_display}</td>
      <td>
        {running
          ? <span className="progress wide"><i style={{ width: `${job.progress}%` }} /></span>
          : <span className={`badge s-${job.status.toLowerCase()}`}>{job.status_display.toLowerCase()}</span>}
        {job.status === 'FAILED' && <small className="gr">{job.error_message}</small>}
      </td>
      <td className="r">{job.row_count ? num(job.row_count) : '-'}</td>
      <td>{new Date(job.created_at).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })}
        <small className="gr">{job.requested_by_name ?? ''}</small>
      </td>
      <td className="r actions">
        {job.download_url
          ? <button className="link-button" onClick={() => download(job.download_url!, job.filename)}>Download ⤓</button>
          : <span className="fine">{running ? 'building…' : '-'}</span>}
        <button className="link-button" onClick={onDelete}>Delete</button>
      </td>
    </tr>
  );
}

/* ------------------------------------------------------------------ *
 * Small shared bits
 * ------------------------------------------------------------------ */
function Modal({ title, children, onClose }: { title: string; children: ReactNode; onClose: () => void }) {
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="card-head"><h2>{title}</h2><button className="icon-btn" onClick={onClose} aria-label="Close">×</button></div>
        {children}
      </div>
    </div>
  );
}

function clean(params: Record<string, string>) {
  return Object.fromEntries(Object.entries(params).filter(([, v]) => v));
}
