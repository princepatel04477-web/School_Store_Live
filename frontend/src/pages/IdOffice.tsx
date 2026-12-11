import { useState, type ReactNode } from 'react';
import { Link, NavLink, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth';
import { api, ApiError, type User } from '../api';
import { STANDARDS, standardLabel, toStandard } from '../components/teacher/StudentForm';
import { IdCardRequestView, RequestRow } from '../components/idcard/IdCardRequestView';
import { idCardRequests, type Page, type RequestStatus } from '../components/idcard/idCardRequests';
import { Skeleton } from '../components/ui/Skeleton';
import { ArrowLeft, ChevronRight, Package, SchoolBuilding, Search, SignOut } from '../components/ui/icons';
import '../components/teacher/teacher.css';

/*
 * ID office panel (/id-office). Our own ID card desk, separate from the boss panel:
 * receives teachers' ID card requests, adds classes and divisions for each school,
 * and makes teacher logins.
 */

type OfficeSchool = {
  id: string;
  name: string;
  code: string;
  city_name: string | null;
  class_count: number;
  teacher_count: number;
  new_request_count: number;
};

type SchoolDetail = {
  id: string;
  name: string;
  code: string;
  city_name: string | null;
  branches: Array<{ id: string; name: string }>;
};

/** A login that can fill this school's ID card forms, whoever made it. */
type SchoolLogin = User & {
  /** Only this school's own teachers can be paused or given a new password here. */
  office_can_change?: boolean;
  password_kept?: boolean;
};

type OfficeClass = {
  id: string;
  school: string;
  branch: string | null;
  branch_name: string | null;
  class_name: string;
  section: string;
  label: string;
  student_count?: number;
  photo_count?: number;
  not_sent_count?: number;
};

function nextPath(next?: string | null) {
  if (!next) return undefined;
  try {
    const u = new URL(next, window.location.origin);
    return `${u.pathname}${u.search}`;
  } catch {
    return undefined;
  }
}

function errorText(err: unknown, fallback: string) {
  return err instanceof ApiError ? err.message : fallback;
}

/* ------------------------------------------------------------------ */
/* Frame                                                               */
/* ------------------------------------------------------------------ */

const NAV = [
  { to: '/id-office', label: 'Requests', icon: Package, end: true },
  { to: '/id-office/schools', label: 'Schools', icon: SchoolBuilding, end: false },
];

function OfficeShell({ children }: { children: ReactNode }) {
  const { user, signOut } = useAuth();
  const location = useLocation();
  const inRequest = location.pathname.startsWith('/id-office/request');
  const inSchool = location.pathname.startsWith('/id-office/school');
  return (
    <div className="tp-app">
      <header className="tp-top">
        <Link to="/id-office" className="tp-top-brand" aria-label="ID office home">
          <span className="brand-mark">S</span>
          <span className="tp-top-who">
            <b>ID office</b>
            <small>{[user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username}</small>
          </span>
        </Link>
        <button type="button" className="tp-icon-btn" onClick={signOut}>
          <SignOut width={20} height={20} />
          <span>Sign out</span>
        </button>
      </header>
      <main className="tp-main">{children}</main>
      <nav className="tp-nav io-nav" aria-label="ID office">
        {NAV.map(({ to, label, icon: Icon, end }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            className={({ isActive }) =>
              isActive || (to === '/id-office' && inRequest) || (to === '/id-office/schools' && inSchool)
                ? 'tp-nav-item is-active'
                : 'tp-nav-item'
            }
          >
            <Icon width={22} height={22} />
            <span>{label}</span>
          </NavLink>
        ))}
      </nav>
    </div>
  );
}

function PageHead({ eyebrow, title, action }: { eyebrow: string; title: string; action?: ReactNode }) {
  return (
    <div className="tp-head">
      <div>
        <span className="eyebrow">{eyebrow}</span>
        <h1>{title}</h1>
      </div>
      {action}
    </div>
  );
}

export default function IdOffice() {
  return (
    <OfficeShell>
      <Routes>
        <Route index element={<RequestsInbox />} />
        <Route path="request/:id" element={<OfficeRequestPage />} />
        <Route path="schools" element={<SchoolsList />} />
        <Route path="school/:id" element={<SchoolPage />} />
        <Route path="*" element={<RequestsInbox />} />
      </Routes>
    </OfficeShell>
  );
}

/* ------------------------------------------------------------------ */
/* Requests                                                            */
/* ------------------------------------------------------------------ */

const FILTERS: Array<[RequestStatus | '', string]> = [
  ['NEW', 'Received'],
  ['PRINTING', 'Printing'],
  ['DELIVERED', 'Delivered'],
  ['CANCELLED', 'Cancelled'],
  ['', 'All'],
];

function RequestList({ school, status }: { school?: string; status: RequestStatus | '' }) {
  const navigate = useNavigate();
  const pages = useInfiniteQuery({
    queryKey: ['id-card-requests', 'office', school || '', status],
    initialPageParam: '',
    queryFn: ({ pageParam }) => {
      if (pageParam) return idCardRequests.page(pageParam);
      const p: Record<string, string> = {};
      if (school) p.school = school;
      if (status) p.status = status;
      return idCardRequests.list(p);
    },
    getNextPageParam: (last) => nextPath(last.next),
  });
  const list = pages.data?.pages.flatMap((p) => p.results) || [];

  if (pages.isLoading) {
    return (
      <div className="tp-skeleton-list" role="status" aria-label="Loading requests">
        {[0, 1, 2].map((i) => (
          <Skeleton key={i} height="76px" />
        ))}
      </div>
    );
  }
  if (pages.isError) {
    return (
      <div className="tp-empty">
        <b>Could not load requests</b>
        <p>Check the internet, then try again.</p>
        <button type="button" className="tp-btn tp-btn-sm" onClick={() => pages.refetch()}>Try again</button>
      </div>
    );
  }
  if (list.length === 0) {
    return (
      <div className="tp-empty">
        <b>{status === 'NEW' ? 'No new requests' : 'Nothing here'}</b>
        <p>Requests teachers send appear here.</p>
      </div>
    );
  }
  return (
    <>
      <div className="tp-list">
        {list.map((r) => (
          <RequestRow key={r.id} req={r} showSchool={!school} onOpen={() => navigate(`/id-office/request/${r.id}`)} />
        ))}
      </div>
      {pages.hasNextPage && (
        <button
          type="button"
          className="tp-btn tp-btn-full tp-more"
          disabled={pages.isFetchingNextPage}
          onClick={() => pages.fetchNextPage()}
        >
          {pages.isFetchingNextPage ? 'Loading...' : 'Show older requests'}
        </button>
      )}
    </>
  );
}

function StatusChips({ value, onChange }: { value: RequestStatus | ''; onChange: (v: RequestStatus | '') => void }) {
  return (
    <div className="tp-sections" role="group" aria-label="Request status">
      {FILTERS.map(([v, label]) => (
        <button key={label} type="button" aria-pressed={value === v} onClick={() => onChange(v)}>
          {label}
        </button>
      ))}
    </div>
  );
}

function RequestsInbox() {
  const [params, setParams] = useSearchParams();
  const raw = params.get('status');
  const status: RequestStatus | '' = raw === 'all' ? '' : ((raw as RequestStatus | null) || 'NEW');
  return (
    <>
      <PageHead eyebrow="ID CARD REQUESTS" title="From teachers" />
      <StatusChips
        value={status}
        onChange={(v) => setParams(v === 'NEW' ? {} : { status: v || 'all' }, { replace: true })}
      />
      <RequestList status={status} />
    </>
  );
}

function OfficeRequestPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  return (
    <>
      <button type="button" className="tp-back tp-link-btn" onClick={() => navigate(-1)}>
        <ArrowLeft width={18} height={18} /> Back
      </button>
      <PageHead eyebrow="ID CARD REQUEST" title="Cards to make" />
      {id && <IdCardRequestView id={id} office />}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Schools                                                             */
/* ------------------------------------------------------------------ */

function SchoolsList() {
  const navigate = useNavigate();
  const [q, setQ] = useState('');
  const pages = useInfiniteQuery({
    queryKey: ['io-schools', q.trim()],
    initialPageParam: '',
    queryFn: ({ pageParam }) => {
      if (pageParam) return api<Page<OfficeSchool>>(pageParam);
      const p = new URLSearchParams({ page_size: '50' });
      if (q.trim()) p.set('search', q.trim());
      return api<Page<OfficeSchool>>(`/id-office/schools/?${p.toString()}`);
    },
    getNextPageParam: (last) => nextPath(last.next),
  });
  const list = pages.data?.pages.flatMap((p) => p.results) || [];

  return (
    <>
      <PageHead eyebrow="SCHOOLS" title="Classes and teachers" />
      <label className="tp-search">
        <Search width={18} height={18} />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search school, code or city" type="search" />
      </label>
      {pages.isLoading ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading schools">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} height="68px" />
          ))}
        </div>
      ) : pages.isError ? (
        <div className="tp-empty">
          <b>Could not load schools</b>
          <button type="button" className="tp-btn tp-btn-sm" onClick={() => pages.refetch()}>Try again</button>
        </div>
      ) : list.length === 0 ? (
        <div className="tp-empty">
          <b>No school found</b>
          <p>Schools are added from the admin portal.</p>
        </div>
      ) : (
        <>
          <div className="tp-list">
            {list.map((s) => (
              <button key={s.id} type="button" className="tp-student" onClick={() => navigate(`/id-office/school/${s.id}`)}>
                <span className="tp-student-body">
                  <b>{s.name}</b>
                  <small>
                    {[s.code, s.city_name].filter(Boolean).join(' · ')} · {s.class_count} {s.class_count === 1 ? 'class' : 'classes'} ·{' '}
                    {s.teacher_count} {s.teacher_count === 1 ? 'teacher' : 'teachers'}
                  </small>
                  {s.new_request_count > 0 && (
                    <span className="tp-tag tp-tag-wait">
                      {s.new_request_count} new {s.new_request_count === 1 ? 'request' : 'requests'}
                    </span>
                  )}
                </span>
                <ChevronRight width={18} height={18} className="tp-chevron" />
              </button>
            ))}
          </div>
          {pages.hasNextPage && (
            <button
              type="button"
              className="tp-btn tp-btn-full tp-more"
              disabled={pages.isFetchingNextPage}
              onClick={() => pages.fetchNextPage()}
            >
              {pages.isFetchingNextPage ? 'Loading...' : 'Show more schools'}
            </button>
          )}
        </>
      )}
    </>
  );
}

type SchoolTab = 'classes' | 'teachers' | 'requests';

function SchoolPage() {
  const { id } = useParams<{ id: string }>();
  const [params, setParams] = useSearchParams();
  const tab = (params.get('tab') || 'classes') as SchoolTab;
  const { data: school, isLoading, isError } = useQuery({
    queryKey: ['io-school', id],
    queryFn: () => api<SchoolDetail>(`/id-office/schools/${id}/`),
    enabled: Boolean(id),
  });

  return (
    <>
      <Link to="/id-office/schools" className="tp-back">
        <ArrowLeft width={18} height={18} /> All schools
      </Link>
      {isError ? (
        <div className="tp-empty">
          <b>This school could not be opened</b>
        </div>
      ) : isLoading || !school ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading school">
          <Skeleton height="56px" />
          <Skeleton height="120px" />
        </div>
      ) : (
        <>
          <PageHead eyebrow={[school.code, school.city_name].filter(Boolean).join(' · ') || 'SCHOOL'} title={school.name} />
          <div className="tp-sections" role="tablist" aria-label="School">
            {(
              [
                ['classes', 'Classes'],
                ['teachers', 'ID card logins'],
                ['requests', 'Requests'],
              ] as Array<[SchoolTab, string]>
            ).map(([v, label]) => (
              <button key={v} type="button" role="tab" aria-pressed={tab === v} aria-selected={tab === v} onClick={() => setParams({ tab: v }, { replace: true })}>
                {label}
              </button>
            ))}
          </div>
          {tab === 'classes' && <ClassesPanel school={school} />}
          {tab === 'teachers' && <TeachersPanel school={school} />}
          {tab === 'requests' && <SchoolRequests schoolId={school.id} />}
        </>
      )}
    </>
  );
}

function SchoolRequests({ schoolId }: { schoolId: string }) {
  const [status, setStatus] = useState<RequestStatus | ''>('');
  return (
    <>
      <StatusChips value={status} onChange={setStatus} />
      <RequestList school={schoolId} status={status} />
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Classes and divisions                                               */
/* ------------------------------------------------------------------ */

const QUICK_DIVISIONS = ['A', 'A B', 'A B C', 'A B C D', 'A B C D E'];

function parseDivisions(text: string) {
  const out: string[] = [];
  for (const part of text.toUpperCase().split(/[\s,]+/)) {
    const v = part.trim().slice(0, 20);
    if (v && !out.includes(v)) out.push(v);
  }
  return out;
}

function ClassesPanel({ school }: { school: SchoolDetail }) {
  const queryClient = useQueryClient();
  const [branch, setBranch] = useState('');
  const [cls, setCls] = useState('1');
  const [divisions, setDivisions] = useState('A B');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [editing, setEditing] = useState(false);

  const classes = useQuery({
    queryKey: ['io-classes', school.id, branch],
    queryFn: () => {
      const p = new URLSearchParams({ school: school.id });
      if (branch) p.set('branch', branch);
      return api<{ results: OfficeClass[] }>(`/id-office/classes/?${p.toString()}`);
    },
  });
  const rows = classes.data?.results || [];

  const groups: Array<{ key: string; label: string; items: OfficeClass[] }> = [];
  for (const c of rows) {
    const key = `${toStandard(c.class_name)}|${c.branch || ''}`;
    let g = groups.find((x) => x.key === key);
    if (!g) {
      g = { key, label: `${standardLabel(toStandard(c.class_name))}${!branch && c.branch_name ? ` · ${c.branch_name}` : ''}`, items: [] };
      groups.push(g);
    }
    g.items.push(c);
  }
  const order = (label: string) => {
    const std = toStandard(label.split(' · ')[0]);
    const i = STANDARDS.indexOf(std);
    return i < 0 ? 99 : i;
  };
  groups.sort((a, b) => order(a.label) - order(b.label));

  const list = parseDivisions(divisions);
  const add = useMutation({
    mutationFn: () =>
      api<{ added: OfficeClass[]; skipped: string[] }>('/id-office/classes/', {
        method: 'POST',
        body: JSON.stringify({ school: school.id, branch: branch || null, class_name: cls, sections: list }),
      }),
    onSuccess: (res) => {
      setError('');
      const parts = [];
      if (res.added.length) parts.push(`Added ${res.added.map((c) => c.label).join(', ')}.`);
      if (res.skipped.length) parts.push(`Already there: ${res.skipped.join(', ')}.`);
      setMessage(parts.join(' '));
      queryClient.invalidateQueries({ queryKey: ['io-classes', school.id] });
      queryClient.invalidateQueries({ queryKey: ['io-schools'] });
    },
    onError: (err) => {
      setMessage('');
      setError(errorText(err, 'Could not add. Check the internet and try again.'));
    },
  });

  const remove = useMutation({
    mutationFn: (id: string) => api(`/id-office/classes/${id}/`, { method: 'DELETE' }),
    onSuccess: () => {
      setError('');
      queryClient.invalidateQueries({ queryKey: ['io-classes', school.id] });
      queryClient.invalidateQueries({ queryKey: ['io-schools'] });
    },
    onError: (err) => setError(errorText(err, 'Could not remove the class.')),
  });

  return (
    <>
      {school.branches.length > 0 && (
        <label className="tp-field io-branch">
          <span>Branch</span>
          <select value={branch} onChange={(e) => setBranch(e.target.value)}>
            <option value="">Whole school (no branch)</option>
            {school.branches.map((b) => (
              <option key={b.id} value={b.id}>{b.name}</option>
            ))}
          </select>
        </label>
      )}

      <form
        className="tp-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!list.length) {
            setError('Type at least one division, for example A.');
            return;
          }
          add.mutate();
        }}
      >
        <b>Add a class with its divisions</b>
        <label className="tp-field">
          <span>Class</span>
          <select value={cls} onChange={(e) => setCls(e.target.value)}>
            {STANDARDS.map((c) => (
              <option key={c} value={c}>{standardLabel(c)}</option>
            ))}
          </select>
        </label>
        <label className="tp-field">
          <span>Divisions (as the school tells us)</span>
          <input
            value={divisions}
            onChange={(e) => setDivisions(e.target.value.toUpperCase())}
            placeholder="A B C"
            maxLength={120}
          />
        </label>
        <div className="tp-sections tp-sections-sm" role="group" aria-label="Quick divisions">
          {QUICK_DIVISIONS.map((d) => (
            <button key={d} type="button" aria-pressed={divisions.trim() === d} onClick={() => setDivisions(d)}>
              {d.split(' ').join(', ')}
            </button>
          ))}
        </div>
        {message && <p className="tp-ok" role="status">{message}</p>}
        {error && <p className="tp-error" role="alert">{error}</p>}
        <button type="submit" className="tp-btn tp-btn-primary tp-btn-full" disabled={add.isPending || !list.length}>
          {add.isPending
            ? 'Adding...'
            : list.length
              ? `Add ${standardLabel(cls)}: ${list.map((d) => `${/^\d+$/.test(cls) ? cls : `${cls} `}${d}`).join(', ')}`
              : 'Add'}
        </button>
      </form>

      <div className="io-class-head">
        <b>{rows.length ? `${rows.length} ${rows.length === 1 ? 'division' : 'divisions'}` : 'No classes yet'}</b>
        {rows.length > 0 && (
          <button type="button" className="tp-link-btn" onClick={() => setEditing((v) => !v)}>
            {editing ? 'Done' : 'Remove a division'}
          </button>
        )}
      </div>

      {classes.isLoading ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading classes">
          <Skeleton height="64px" />
          <Skeleton height="64px" />
        </div>
      ) : rows.length === 0 ? (
        <div className="tp-empty">
          <p>Add the classes and divisions the school gave you. Teachers see them straight away.</p>
        </div>
      ) : (
        <div className="tp-list">
          {groups.map((g) => (
            <section key={g.key} className="io-class-group">
              <b>{g.label}</b>
              <div className="io-divisions">
                {g.items.map((c) => {
                  const n = c.student_count || 0;
                  return (
                    <span key={c.id} className="io-division">
                      <strong>{c.label}</strong>
                      <small>
                        {n} {n === 1 ? 'student' : 'students'}
                        {c.not_sent_count ? `, ${c.not_sent_count} not sent` : ''}
                      </small>
                      {editing && (
                        <button
                          type="button"
                          className="tp-tile-remove"
                          disabled={n > 0 || remove.isPending}
                          title={n > 0 ? 'Has students' : `Remove ${c.label}`}
                          onClick={() => remove.mutate(c.id)}
                        >
                          {n > 0 ? 'Has students' : 'Remove'}
                        </button>
                      )}
                    </span>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Teacher logins                                                      */
/* ------------------------------------------------------------------ */

function TeachersPanel({ school }: { school: SchoolDetail }) {
  const queryClient = useQueryClient();
  const [showAdd, setShowAdd] = useState(false);
  const [form, setForm] = useState({ first_name: '', last_name: '', phone: '', branch: '' });
  const [made, setMade] = useState<User | null>(null);
  const [error, setError] = useState('');
  const [pins, setPins] = useState<Record<string, string>>({});

  const teachers = useQuery({
    queryKey: ['io-teachers', school.id],
    queryFn: () => api<{ results: SchoolLogin[] }>(`/id-office/teachers/?school=${school.id}`),
  });
  const list = teachers.data?.results || [];
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['io-teachers', school.id] });
    queryClient.invalidateQueries({ queryKey: ['io-schools'] });
  };

  const create = useMutation({
    mutationFn: () =>
      api<User>('/id-office/teachers/', {
        method: 'POST',
        body: JSON.stringify({ school: school.id, ...form, branch: form.branch || null }),
      }),
    onSuccess: (u) => {
      setError('');
      setMade(u);
      setForm({ first_name: '', last_name: '', phone: '', branch: form.branch });
      setShowAdd(false);
      refresh();
    },
    onError: (err) => setError(errorText(err, 'Could not make the login. Try again.')),
  });

  const toggle = useMutation({
    mutationFn: (u: User) =>
      api<User>(`/id-office/teachers/${u.id}/`, { method: 'PATCH', body: JSON.stringify({ is_active: !u.is_active }) }),
    onSuccess: refresh,
    onError: (err) => setError(errorText(err, 'Could not change the login.')),
  });

  const newPin = useMutation({
    mutationFn: (u: User) => api<{ id: string; issued_password: string }>(`/id-office/teachers/${u.id}/password/`, { method: 'POST' }),
    onSuccess: (res) => {
      setPins((p) => ({ ...p, [res.id]: res.issued_password }));
      refresh();
    },
    onError: (err) => setError(errorText(err, 'Could not make a new password.')),
  });

  return (
    <>
      {made && (
        <div className="tp-ok tp-sent-box" role="status">
          <b>Login made for {made.first_name}</b>
          <span>
            User ID <strong className="io-code">{made.username}</strong> · Password{' '}
            <strong className="io-code">{made.issued_password || '-'}</strong>
          </span>
          <span>Share these with the teacher. They sign in at the store's Login page.</span>
        </div>
      )}

      {!showAdd ? (
        <button type="button" className="tp-btn tp-btn-primary tp-btn-full" onClick={() => { setShowAdd(true); setMade(null); }}>
          + New teacher login
        </button>
      ) : (
        <form
          className="tp-form"
          onSubmit={(e) => {
            e.preventDefault();
            create.mutate();
          }}
        >
          <b>New teacher login</b>
          <div className="tp-row">
            <label className="tp-field">
              <span>First name</span>
              <input value={form.first_name} onChange={(e) => setForm({ ...form, first_name: e.target.value })} required maxLength={150} />
            </label>
            <label className="tp-field">
              <span>Last name</span>
              <input value={form.last_name} onChange={(e) => setForm({ ...form, last_name: e.target.value })} maxLength={150} />
            </label>
          </div>
          <label className="tp-field">
            <span>Mobile number</span>
            <input
              value={form.phone}
              onChange={(e) => setForm({ ...form, phone: e.target.value })}
              inputMode="numeric"
              maxLength={14}
              placeholder="10 digits"
            />
          </label>
          {school.branches.length > 0 && (
            <label className="tp-field">
              <span>Branch</span>
              <select value={form.branch} onChange={(e) => setForm({ ...form, branch: e.target.value })}>
                <option value="">Whole school</option>
                {school.branches.map((b) => (
                  <option key={b.id} value={b.id}>{b.name}</option>
                ))}
              </select>
            </label>
          )}
          <p className="tp-hint">A 6-digit user ID and 6-digit password are made for them.</p>
          {error && <p className="tp-error" role="alert">{error}</p>}
          <div className="tp-row">
            <button type="button" className="tp-btn" onClick={() => setShowAdd(false)}>Cancel</button>
            <button type="submit" className="tp-btn tp-btn-primary" disabled={create.isPending}>
              {create.isPending ? 'Making...' : 'Make login'}
            </button>
          </div>
        </form>
      )}
      {!showAdd && error && <p className="tp-error" role="alert">{error}</p>}

      {teachers.isLoading ? (
        <div className="tp-skeleton-list io-gap" role="status" aria-label="Loading teachers">
          <Skeleton height="88px" />
          <Skeleton height="88px" />
        </div>
      ) : list.length === 0 ? (
        <div className="tp-empty io-gap">
          <b>No logins for this school yet</b>
          <p>Make one for each teacher who fills ID card forms.</p>
        </div>
      ) : (
        <>
          <p className="tp-progress io-gap">
            {list.length} {list.length === 1 ? 'login' : 'logins'} for this school, including ones made from the boss panel.
          </p>
          <div className="tp-list">
            {list.map((u) => {
              const pin = pins[u.id] || u.issued_password;
              const roleTag =
                u.role === 'SCHOOL_ADMIN' ? 'School admin' : u.all_schools_access ? 'Teacher, every school' : 'Teacher';
              return (
                <div key={u.id} className="tp-student io-teacher">
                  <span className="tp-student-body">
                    <b>{[u.first_name, u.last_name].filter(Boolean).join(' ') || u.username}</b>
                    <small>
                      User ID <strong className="io-code">{u.username}</strong>
                      {' · '}Password{' '}
                      {pin ? (
                        <strong className="io-code">{pin}</strong>
                      ) : u.office_can_change ? (
                        'not saved, tap New password'
                      ) : (
                        'not saved'
                      )}
                    </small>
                    <small>
                      {[roleTag, u.all_schools_access ? '' : u.branch_name || 'Whole school', u.phone].filter(Boolean).join(' · ')}
                    </small>
                    <span className={u.is_active ? 'tp-tag tp-tag-sent' : 'tp-tag tp-tag-stop'}>
                      {u.is_active ? 'Can sign in' : 'Paused'}
                    </span>
                  </span>
                  {u.office_can_change ? (
                    <span className="io-teacher-actions">
                      <button type="button" className="tp-btn tp-btn-sm" disabled={newPin.isPending} onClick={() => newPin.mutate(u)}>
                        New password
                      </button>
                      <button type="button" className="tp-btn tp-btn-sm" disabled={toggle.isPending} onClick={() => toggle.mutate(u)}>
                        {u.is_active ? 'Pause' : 'Turn on'}
                      </button>
                    </span>
                  ) : (
                    <small className="tp-hint">Changed from the boss panel, Teachers and ID Access.</small>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}
    </>
  );
}
