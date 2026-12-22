import { useState, type ReactNode } from 'react';
import { Link, NavLink, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError, type User } from '../../api';
import { STANDARDS, standardLabel, toStandard } from '../teacher/StudentForm';
import { IdCardRequestView, RequestRow } from './IdCardRequestView';
import { idCardRequests, type Page, type RequestStatus } from './idCardRequests';
import { TeacherControlView } from '../admin/TeacherControlView';
import { IdCardTemplateEditor } from './IdCardTemplateEditor';
import { PrintingQueueView } from './PrintingQueueView';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { Skeleton } from '../ui/Skeleton';
import { shareContent } from '../../native/share';
import { ArrowLeft, ChevronRight, Search } from '../ui/icons';
import { hasStoreHistory } from '../BackButton';
import '../teacher/teacher.css';

export type OfficeSchool = {
  id: string;
  name: string;
  code: string;
  city_name: string | null;
  class_count: number;
  teacher_count: number;
  new_request_count: number;
};

export type SchoolDetail = {
  id: string;
  name: string;
  code: string;
  city_name: string | null;
  contact_email?: string;
  id_card_notification_emails?: string;
  student_template_active?: boolean;
  teacher_template_active?: boolean;
  branches: Array<{ id: string; name: string }>;
};

type SchoolLogin = User & {
  office_can_change?: boolean;
  password_set?: boolean;
};

type LoginWithLink = SchoolLogin & { setup_token: string; setup_expires_at: string };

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

/**
 * Unified Teachers & ID Office workspace.
 * Reused inside BossPanel (`/boss/id-office/*`) and standalone (`/id-office/*`).
 */
export function IdOfficeWorkspace({
  basePath = '/id-office',
  mode = 'office',
  showTopTabs = true,
  renderTemplatesTab,
  renderTemplatesIndex,
  renderPrintingIndex,
}: {
  basePath?: string;
  mode?: 'boss' | 'office';
  showTopTabs?: boolean;
  renderTemplatesTab?: (school: SchoolDetail) => ReactNode;
  renderTemplatesIndex?: () => ReactNode;
  renderPrintingIndex?: () => ReactNode;
}) {
  const location = useLocation();
  const inRequest = location.pathname.startsWith(`${basePath}/request`);
  const inSchool = location.pathname.startsWith(`${basePath}/school`);

  const tabs: Array<{ to: string; label: string; active: boolean }> = [
    ...(mode === 'boss'
      ? [{ to: `${basePath}/teachers`, label: 'Teachers & Access', active: location.pathname.startsWith(`${basePath}/teachers`) }]
      : []),
    {
      to: `${basePath}/schools`,
      label: 'Schools',
      active: location.pathname === `${basePath}/schools` || inSchool,
    },
    {
      to: basePath,
      label: 'ID Card Requests',
      active:
        location.pathname === basePath ||
        location.pathname === `${basePath}/` ||
        inRequest,
    },
    {
      to: `${basePath}/templates`,
      label: 'Design Templates',
      active: location.pathname.startsWith(`${basePath}/templates`),
    },
    {
      to: `${basePath}/printing`,
      label: 'Printing',
      active: location.pathname.startsWith(`${basePath}/printing`),
    },
  ];

  return (
    <div className="io-workspace">
      {showTopTabs && (
        <nav className="tp-sections" role="tablist" aria-label="Teachers and ID Office sections" style={{ marginBottom: '16px' }}>
          {tabs.map((tab) => (
            <NavLink
              key={tab.to}
              to={tab.to}
              role="tab"
              aria-selected={tab.active}
              className="tp-btn tp-btn-sm"
              style={
                tab.active
                  ? { background: 'var(--brand)', borderColor: 'var(--brand)', color: 'var(--on-brand)' }
                  : undefined
              }
            >
              {tab.label}
            </NavLink>
          ))}
        </nav>
      )}

      <Routes>
        <Route index element={<RequestsInbox basePath={basePath} />} />
        <Route path="request/:id" element={<OfficeRequestPage basePath={basePath} />} />
        <Route path="schools" element={<SchoolsList basePath={basePath} />} />
        <Route
          path="school/:id"
          element={<SchoolPage basePath={basePath} renderTemplatesTab={renderTemplatesTab} />}
        />
        {mode === 'boss' && (
          <Route
            path="teachers"
            element={
              <>
                <PageHead eyebrow="TEACHERS & ACCESS" title="Teacher accounts" />
                <TeacherControlView />
              </>
            }
          />
        )}
        <Route
          path="templates"
          element={
            renderTemplatesIndex ? (
              renderTemplatesIndex()
            ) : (
              <TemplatesSectionPlaceholder basePath={basePath} />
            )
          }
        />
        <Route
          path="printing"
          element={
            renderPrintingIndex ? (
              renderPrintingIndex()
            ) : (
              <PrintingSectionPlaceholder basePath={basePath} />
            )
          }
        />
        <Route path="*" element={<RequestsInbox basePath={basePath} />} />
      </Routes>
    </div>
  );
}

function TemplatesSectionPlaceholder({ basePath }: { basePath: string }) {
  const [schoolId, setSchoolId] = useState('');
  const schoolsQ = useQuery({
    queryKey: ['io-schools-tpl-picker'],
    queryFn: () => api<Page<OfficeSchool>>('/id-office/schools/?page_size=200'),
  });
  const schools = schoolsQ.data?.results || [];
  const chosen = schools.find((s) => s.id === schoolId) || schools[0];
  return (
    <>
      <PageHead eyebrow="DESIGN TEMPLATES" title="School ID card templates" />
      {schools.length === 0 ? (
        <div className="tp-empty">
          <b>No schools found</b>
          <p>Add a school first to configure student and teacher ID card templates.</p>
          <Link to={`${basePath}/schools`} className="tp-btn tp-btn-primary tp-btn-sm">
            Open schools
          </Link>
        </div>
      ) : (
        <>
          <label className="tp-field" style={{ maxWidth: 360, marginBottom: 14 }}>
            <span>Select school</span>
            <select value={chosen?.id || ''} onChange={(e) => setSchoolId(e.target.value)}>
              {schools.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name} ({s.code})
                </option>
              ))}
            </select>
          </label>
          {chosen && <IdCardTemplateEditor schoolId={chosen.id} schoolName={chosen.name} />}
        </>
      )}
    </>
  );
}

function PrintingSectionPlaceholder({ basePath }: { basePath: string }) {
  return <PrintingQueueView basePath={basePath} />;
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

function RequestList({ basePath, school, status }: { basePath: string; school?: string; status: RequestStatus | '' }) {
  const navigate = useNavigate();
  const pages = useInfiniteQuery({
    queryKey: ['id-card-requests', 'office', school || '', status],
    refetchInterval: 15000,
    refetchOnMount: 'always',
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
          <RequestRow key={r.id} req={r} showSchool={!school} onOpen={() => navigate(`${basePath}/request/${r.id}`)} />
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

function RequestsInbox({ basePath }: { basePath: string }) {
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
      <RequestList basePath={basePath} status={status} />
    </>
  );
}

function OfficeRequestPage({ basePath }: { basePath: string }) {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  return (
    <>
      <button
        type="button"
        className="tp-back tp-link-btn"
        onClick={() => (hasStoreHistory() ? navigate(-1) : navigate(basePath))}
      >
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

function SchoolsList({ basePath }: { basePath: string }) {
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
      <PageHead eyebrow="SCHOOLS" title="Classes, logins and templates" />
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
              <button key={s.id} type="button" className="tp-student" onClick={() => navigate(`${basePath}/school/${s.id}`)}>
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

type SchoolTab = 'classes' | 'teachers' | 'requests' | 'templates';

function SchoolPage({
  basePath,
  renderTemplatesTab,
}: {
  basePath: string;
  renderTemplatesTab?: (school: SchoolDetail) => ReactNode;
}) {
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
      <Link to={`${basePath}/schools`} className="tp-back">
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
                ['templates', 'Design Templates'],
              ] as Array<[SchoolTab, string]>
            ).map(([v, label]) => (
              <button key={v} type="button" role="tab" aria-pressed={tab === v} aria-selected={tab === v} onClick={() => setParams({ tab: v }, { replace: true })}>
                {label}
              </button>
            ))}
          </div>
          {tab === 'classes' && <ClassesPanel school={school} />}
          {tab === 'teachers' && <TeachersPanel school={school} />}
          {tab === 'requests' && <SchoolRequests basePath={basePath} school={school} />}
          {tab === 'templates' && (
            renderTemplatesTab ? (
              renderTemplatesTab(school)
            ) : (
              <IdCardTemplateEditor schoolId={school.id} schoolName={school.name} />
            )
          )}
        </>
      )}
    </>
  );
}

function SchoolRequests({ basePath, school }: { basePath: string; school: SchoolDetail }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<RequestStatus | ''>('');
  const [emails, setEmails] = useState(school.id_card_notification_emails || '');
  const [savedMsg, setSavedMsg] = useState('');
  const [errMsg, setErrMsg] = useState('');

  const saveEmails = useMutation({
    mutationFn: () =>
      api<SchoolDetail>(`/id-office/schools/${school.id}/`, {
        method: 'PATCH',
        body: JSON.stringify({ id_card_notification_emails: emails }),
      }),
    onSuccess: (updated) => {
      setErrMsg('');
      setEmails(updated.id_card_notification_emails || '');
      setSavedMsg('Confirmation email recipients saved.');
      queryClient.invalidateQueries({ queryKey: ['io-school', school.id] });
    },
    onError: (err) => {
      setSavedMsg('');
      setErrMsg(errorText(err, 'Could not save email recipients.'));
    },
  });

  return (
    <>
      <div className="tp-form" style={{ marginBottom: 14 }}>
        <label className="tp-field">
          <span>Confirmation email recipients for this school (comma-separated)</span>
          <input
            value={emails}
            onChange={(e) => setEmails(e.target.value)}
            placeholder={school.contact_email || 'office@school.edu, principal@school.edu'}
          />
        </label>
        {savedMsg && <p className="tp-ok" role="status">{savedMsg}</p>}
        {errMsg && <p className="tp-error" role="alert">{errMsg}</p>}
        <button
          type="button"
          className="tp-btn tp-btn-sm"
          style={{ justifySelf: 'start' }}
          disabled={saveEmails.isPending}
          onClick={() => saveEmails.mutate()}
        >
          {saveEmails.isPending ? 'Saving...' : 'Save notification recipients'}
        </button>
      </div>
      <StatusChips value={status} onChange={setStatus} />
      <RequestList basePath={basePath} school={school.id} status={status} />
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

/** Shown once, right after the link is made. The server keeps only a hash of it. */
function SetupLinkBox({ login, isNew, onClose }: { login: LoginWithLink; isNew: boolean; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const name = login.first_name || login.username;
  const url = `${window.location.origin}/login?setup_token=${encodeURIComponent(login.setup_token)}`;
  const until = new Date(login.setup_expires_at).toLocaleString('en-IN', {
    day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit',
  });
  const text = `Your School Store teacher login.\nUser ID: ${login.username}\nOpen this link to choose your password. It works once, until ${until}:`;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(`${text}\n${url}`);
      setCopied(true);
      setCopyFailed(false);
    } catch {
      setCopyFailed(true);
    }
  };

  return (
    <div className="tp-ok tp-sent-box io-link-box" role="status">
      <b>{isNew ? `Login made for ${name}` : `New setup link for ${name}`}</b>
      <span>
        User ID <strong className="io-code">{login.username}</strong>
      </span>
      <span className="io-link">{url}</span>
      <span>
        Send this link to the teacher. They open it and choose their own password. It works once, until {until}, and is
        not shown again.
      </span>
      {copyFailed && <span role="alert">Could not copy. Press and hold the link to copy it.</span>}
      <span className="io-teacher-actions">
        <button type="button" className="tp-btn tp-btn-sm tp-btn-primary" onClick={() => void copy()}>
          {copied ? 'Copied' : 'Copy message'}
        </button>
        {'share' in navigator && (
          <button
            type="button"
            className="tp-btn tp-btn-sm"
            onClick={() => void shareContent({ title: 'School Store teacher login', text, url })}
          >
            Share
          </button>
        )}
        <button type="button" className="tp-btn tp-btn-sm" onClick={onClose}>Done</button>
      </span>
    </div>
  );
}

function TeachersPanel({ school }: { school: SchoolDetail }) {
  const queryClient = useQueryClient();
  const [showAdd, setShowAdd] = useState(false);
  const [form, setForm] = useState({ first_name: '', last_name: '', phone: '', branch: '' });
  const [link, setLink] = useState<{ login: LoginWithLink; isNew: boolean } | null>(null);
  const [asking, setAsking] = useState<SchoolLogin | null>(null);
  const [error, setError] = useState('');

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
      api<LoginWithLink>('/id-office/teachers/', {
        method: 'POST',
        body: JSON.stringify({ school: school.id, ...form, branch: form.branch || null }),
      }),
    onSuccess: (u) => {
      setError('');
      setLink({ login: u, isNew: true });
      setForm({ first_name: '', last_name: '', phone: '', branch: form.branch });
      setShowAdd(false);
      refresh();
    },
    onError: (err) => setError(errorText(err, 'Could not make the login. Try again.')),
  });

  const toggle = useMutation({
    mutationFn: (u: User) =>
      api<User>(`/id-office/teachers/${u.id}/`, { method: 'PATCH', body: JSON.stringify({ is_active: !u.is_active }) }),
    onSuccess: (u) => {
      setError('');
      // A paused login cannot use its link, so do not leave one on screen to send.
      if (!u.is_active) setLink((l) => (l?.login.id === u.id ? null : l));
      refresh();
    },
    onError: (err) => setError(errorText(err, 'Could not change the login.')),
  });

  const newLink = useMutation({
    mutationFn: (u: User) => api<LoginWithLink>(`/id-office/teachers/${u.id}/setup-link/`, { method: 'POST' }),
    onSuccess: (u) => {
      setError('');
      setLink({ login: u, isNew: false });
      refresh();
    },
    onError: (err) => setError(errorText(err, 'Could not make a setup link.')),
    onSettled: () => setAsking(null),
  });

  return (
    <>
      {link?.isNew && (
        <SetupLinkBox key={link.login.setup_token} login={link.login} isNew onClose={() => setLink(null)} />
      )}
      <ConfirmDialog
        open={asking !== null}
        title="Make a new setup link?"
        message={`${asking?.first_name || asking?.username || 'The teacher'} will be signed out and the old password will stop working. They choose a new one with the link.`}
        confirmLabel="Make link"
        busy={newLink.isPending}
        onConfirm={() => asking && newLink.mutate(asking)}
        onCancel={() => setAsking(null)}
      />

      {!showAdd ? (
        <button type="button" className="tp-btn tp-btn-primary tp-btn-full" onClick={() => { setShowAdd(true); setLink(null); }}>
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
          <p className="tp-hint">You get a 6-digit user ID and a one-time link. The teacher opens the link and chooses a password.</p>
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
              const roleTag =
                u.role === 'SCHOOL_ADMIN' ? 'School admin' : u.all_schools_access ? 'Teacher, every school' : 'Teacher';
              return (
                <div key={u.id} className="tp-student io-teacher">
                  <span className="tp-student-body">
                    <b>{[u.first_name, u.last_name].filter(Boolean).join(' ') || u.username}</b>
                    <small>
                      User ID <strong className="io-code">{u.username}</strong>
                      {' · '}
                      {u.password_set ? 'Password set' : 'Password not chosen yet'}
                    </small>
                    <small>
                      {[roleTag, u.all_schools_access ? '' : u.branch_name || 'Whole school', u.phone].filter(Boolean).join(' · ')}
                    </small>
                    <span className={u.is_active && u.password_set ? 'tp-tag tp-tag-sent' : 'tp-tag tp-tag-stop'}>
                      {!u.is_active ? 'Paused' : u.password_set ? 'Can sign in' : 'Waiting for setup'}
                    </span>
                  </span>
                  {u.office_can_change ? (
                    <span className="io-teacher-actions">
                      {u.is_active && (
                        <button
                          type="button"
                          className="tp-btn tp-btn-sm"
                          disabled={newLink.isPending}
                          onClick={() => (u.password_set ? setAsking(u) : newLink.mutate(u))}
                        >
                          New setup link
                        </button>
                      )}
                      <button type="button" className="tp-btn tp-btn-sm" disabled={toggle.isPending} onClick={() => toggle.mutate(u)}>
                        {u.is_active ? 'Pause' : 'Turn on'}
                      </button>
                    </span>
                  ) : (
                    <small className="tp-hint">Changed from the boss panel, Teachers &amp; ID Office.</small>
                  )}
                  {link && !link.isNew && link.login.id === u.id && (
                    <SetupLinkBox key={link.login.setup_token} login={link.login} isNew={false} onClose={() => setLink(null)} />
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
