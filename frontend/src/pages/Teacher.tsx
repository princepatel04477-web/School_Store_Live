import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Link, Navigate, NavLink, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth';
import { api, ApiError, money, portalApi, type Order } from '../api';
import { StudentPhoto } from '../components/teacher/StudentPhoto';
import { TeacherIdCardPreview } from '../components/teacher/TeacherIdCardPreview';
import {
  STANDARDS,
  StudentForm,
  missingForIdCard,
  standardLabel,
  toStandard,
  type TeacherStudent,
} from '../components/teacher/StudentForm';
import { IdCardMark, markLineClass } from '../components/idcard/IdCardMark';
import { IdCardRequestView, RequestRow } from '../components/idcard/IdCardRequestView';
import { cardCount, idCardRequests, shortDate } from '../components/idcard/idCardRequests';
import { Skeleton } from '../components/ui/Skeleton';
import {
  ArrowLeft,
  Check,
  ChevronRight,
  Package,
  Receipt,
  SchoolBuilding,
  Search,
  SignOut,
  Users,
} from '../components/ui/icons';
import '../components/teacher/teacher.css';

type SchoolClassItem = {
  id: string;
  school: string;
  school_name: string;
  branch: string | null;
  branch_name: string | null;
  class_name: string;
  section: string;
  label: string;
  student_count?: number;
  photo_count?: number;
  not_sent_count?: number;
};

type Page<T> = { results: T[]; next?: string | null; count?: number };

/** DRF gives an absolute `next` URL; api() wants the /api/... path. */
function nextPath(next?: string | null) {
  if (!next) return undefined;
  try {
    const u = new URL(next, window.location.origin);
    return `${u.pathname}${u.search}`;
  } catch {
    return undefined;
  }
}

/* ------------------------------------------------------------------ */
/* Which school / branch the teacher is looking at                     */
/* ------------------------------------------------------------------ */

type Scope = { state: string; city: string; school: string; branch: string };
const SCOPE_KEY = 'tp-scope';

function readSavedScope(): Scope {
  try {
    const raw = sessionStorage.getItem(SCOPE_KEY);
    if (raw) return { state: '', city: '', school: '', branch: '', ...JSON.parse(raw) };
  } catch {
    /* storage blocked */
  }
  return { state: '', city: '', school: '', branch: '' };
}

function useScopeState() {
  const { user } = useAuth();
  const allAccess = Boolean(user?.all_schools_access);
  const userSchool = typeof user?.school === 'string' ? user.school : '';
  const [picked, setPicked] = useState<Scope>(readSavedScope);

  useEffect(() => {
    if (!allAccess) return;
    try {
      sessionStorage.setItem(SCOPE_KEY, JSON.stringify(picked));
    } catch {
      /* storage blocked */
    }
  }, [allAccess, picked]);

  const { data: citiesData } = useQuery({
    queryKey: ['teacher-cities'],
    queryFn: () => portalApi.cities({ page_size: '200' }),
    enabled: allAccess,
    staleTime: 10 * 60 * 1000,
  });
  const { data: schoolsData } = useQuery({
    queryKey: ['teacher-schools'],
    queryFn: () => portalApi.schools({ page_size: '200' }),
    enabled: allAccess,
    staleTime: 10 * 60 * 1000,
  });
  const { data: branchesData } = useQuery({
    queryKey: ['teacher-branches', picked.city, picked.school],
    queryFn: () => {
      const p: Record<string, string> = {};
      if (picked.city) p.city = picked.city;
      if (picked.school) p.school = picked.school;
      return portalApi.branches(p);
    },
    enabled: allAccess && Boolean(picked.school),
    staleTime: 10 * 60 * 1000,
  });

  const cities = citiesData?.results || [];
  const states = useMemo(
    () => Array.from(new Set(cities.map((c) => c.state).filter(Boolean))).sort(),
    [cities],
  );
  const schools = (schoolsData?.results || []) as Array<{ id: string; name: string; city?: string; is_public_store?: boolean }>;
  const branches = branchesData?.results || [];

  const schoolName = allAccess
    ? schools.find((s) => s.id === picked.school)?.name || ''
    : user?.school_name || '';
  const branchName = allAccess
    ? branches.find((b) => b.id === picked.branch)?.display_name || ''
    : user?.branch_name || '';

  return {
    user,
    allAccess,
    schoolId: allAccess ? picked.school : userSchool,
    branchId: allAccess ? picked.branch : user?.branch || '',
    cityId: allAccess ? picked.city : user?.city || '',
    schoolName,
    branchName,
    picked,
    setPicked,
    states,
    cities: picked.state ? cities.filter((c) => c.state.toLowerCase() === picked.state.toLowerCase()) : cities,
    schools: picked.city ? schools.filter((s) => !s.city || s.city === picked.city) : schools,
    branches,
  };
}

type ScopeCtx = ReturnType<typeof useScopeState>;
const ScopeContext = createContext<ScopeCtx | null>(null);

function useScope(): ScopeCtx {
  const ctx = useContext(ScopeContext);
  if (!ctx) throw new Error('useScope outside the teacher portal');
  return ctx;
}

/* ------------------------------------------------------------------ */
/* Page frame                                                          */
/* ------------------------------------------------------------------ */

const NAV = [
  { to: '/teacher', label: 'Classes', icon: SchoolBuilding, end: true },
  { to: '/teacher/students', label: 'Students', icon: Users, end: false },
  { to: '/teacher/orders', label: 'Send', icon: Package, end: false },
  { to: '/teacher/history', label: 'History', icon: Receipt, end: false },
];

function TeacherShell({ children }: { children: ReactNode }) {
  const scope = useScope();
  const { signOut } = useAuth();
  const location = useLocation();
  const name =
    [scope.user?.first_name, scope.user?.last_name].filter(Boolean).join(' ') || 'Teacher';
  const where = scope.allAccess
    ? scope.schoolName
      ? `${scope.schoolName}${scope.branchName ? `, ${scope.branchName}` : ''}`
      : 'Every school'
    : `${scope.schoolName || 'Your school'}${scope.branchName ? `, ${scope.branchName}` : ''}`;
  const isStudentsArea = location.pathname.startsWith('/teacher/student');
  const isOrderArea = location.pathname.startsWith('/teacher/order');
  const isHistoryArea = location.pathname.startsWith('/teacher/request');

  return (
    <div className="tp-app">
      <header className="tp-top">
        <Link to="/teacher" className="tp-top-brand" aria-label="Teacher portal home">
          <span className="brand-mark">S</span>
          <span className="tp-top-who">
            <b>{name}</b>
            <small>{where}</small>
          </span>
        </Link>
        <button type="button" className="tp-icon-btn" onClick={signOut}>
          <SignOut width={20} height={20} />
          <span>Sign out</span>
        </button>
      </header>
      <main className="tp-main">{children}</main>
      <nav className="tp-nav" aria-label="Teacher portal">
        {NAV.map(({ to, label, icon: Icon, end }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            className={({ isActive }) =>
              isActive ||
              (to === '/teacher/students' && isStudentsArea) ||
              (to === '/teacher/orders' && isOrderArea) ||
              (to === '/teacher/history' && isHistoryArea)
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

export default function Teacher() {
  const scope = useScopeState();
  return (
    <ScopeContext.Provider value={scope}>
      <TeacherShell>
        <Routes>
          <Route index element={<ClassesView />} />
          <Route path="classes" element={<ClassesView />} />
          <Route path="students" element={<StudentsView />} />
          <Route path="student/:id" element={<StudentFormPage />} />
          <Route path="orders" element={<SendView />} />
          {/* ID cards go to the ID office as a request now; old links land on the Send tab. */}
          <Route path="order/:id" element={<Navigate to="/teacher/orders" replace />} />
          <Route path="history" element={<HistoryView />} />
          <Route path="request/:id" element={<RequestPage />} />
          <Route path="*" element={<ClassesView />} />
        </Routes>
      </TeacherShell>
    </ScopeContext.Provider>
  );
}

/** Teachers with every school choose which one to work on; others see nothing here. */
function ScopePicker() {
  const scope = useScope();
  const [open, setOpen] = useState(!scope.picked.school);
  if (!scope.allAccess) return null;
  const set = (patch: Partial<Scope>) => scope.setPicked((p) => ({ ...p, ...patch }));

  return (
    <section className="tp-scope">
      <div className="tp-scope-head">
        <div>
          <small>Working on</small>
          <b>
            {scope.schoolName
              ? `${scope.schoolName}${scope.branchName ? `, ${scope.branchName}` : ''}`
              : 'Every school (choose one to add students)'}
          </b>
        </div>
        <button type="button" className="tp-btn tp-btn-sm" onClick={() => setOpen((v) => !v)}>
          {open ? 'Done' : 'Change'}
        </button>
      </div>
      {open && (
        <div className="tp-scope-body">
          <div className="tp-row">
            <label className="tp-field">
              <span>State</span>
              <select value={scope.picked.state} onChange={(e) => set({ state: e.target.value, city: '', school: '', branch: '' })}>
                <option value="">Any</option>
                {scope.states.map((s) => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
            </label>
            <label className="tp-field">
              <span>City</span>
              <select value={scope.picked.city} onChange={(e) => set({ city: e.target.value, school: '', branch: '' })}>
                <option value="">Any</option>
                {scope.cities.map((c) => (
                  <option key={c.id} value={c.id}>{c.name}</option>
                ))}
              </select>
            </label>
          </div>
          <label className="tp-field">
            <span>School</span>
            <select value={scope.picked.school} onChange={(e) => set({ school: e.target.value, branch: '' })}>
              <option value="">Every school</option>
              {scope.schools.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}{s.is_public_store === false ? ' (ID card only)' : ''}
                </option>
              ))}
            </select>
          </label>
          {scope.picked.school && scope.branches.length > 0 && (
            <label className="tp-field">
              <span>Branch</span>
              <select value={scope.picked.branch} onChange={(e) => set({ branch: e.target.value })}>
                <option value="">Every branch</option>
                {scope.branches.map((b) => (
                  <option key={b.id} value={b.id}>{b.display_name}</option>
                ))}
              </select>
            </label>
          )}
        </div>
      )}
    </section>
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

/** "1 student", "3 students". */
function countLabel(n: number, one: string, many = `${one}s`) {
  return `${n} ${n === 1 ? one : many}`;
}

function rosterQuery(cls: string, sec: string) {
  const p = new URLSearchParams();
  if (cls && cls !== 'All') p.set('class', cls);
  if (sec) p.set('section', sec);
  return p.toString();
}

function useClasses() {
  const scope = useScope();
  return useQuery({
    queryKey: ['teacher-classes', scope.schoolId, scope.branchId],
    queryFn: () => {
      const p = new URLSearchParams({ page_size: '50' });
      if (scope.schoolId) p.set('school', scope.schoolId);
      if (scope.branchId) p.set('branch', scope.branchId);
      return api<Page<SchoolClassItem>>(`/classes/?${p.toString()}`);
    },
  });
}

/* ------------------------------------------------------------------ */
/* Classes                                                             */
/* ------------------------------------------------------------------ */

function ClassesView() {
  const navigate = useNavigate();
  const scope = useScope();
  const { data, isLoading } = useClasses();
  const classes = data?.results || [];

  const totals = classes.reduce(
    (acc, c) => ({
      students: acc.students + (c.student_count || 0),
      photos: acc.photos + (c.photo_count || 0),
      notSent: acc.notSent + (c.not_sent_count || 0),
    }),
    { students: 0, photos: 0, notSent: 0 },
  );

  return (
    <>
      <ScopePicker />
      <PageHead eyebrow="CLASSES" title="Your classes" />

      {classes.length > 0 && (
        <p className="tp-progress">
          {countLabel(totals.students, 'student')} in {countLabel(classes.length, 'class', 'classes')},{' '}
          {totals.photos} with an ID card photo.
          {totals.notSent > 0 && (
            <>
              {' '}
              <Link to="/teacher/orders">{countLabel(totals.notSent, 'ID card')} not sent yet.</Link>
            </>
          )}
        </p>
      )}

      {isLoading ? (
        <div className="tp-tiles" role="status" aria-label="Loading classes">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} height="92px" />
          ))}
        </div>
      ) : classes.length > 0 ? (
        <>
          <div className="tp-tiles">
            {classes.map((c) => {
              const n = c.student_count || 0;
              const photos = c.photo_count || 0;
              const notSent = c.not_sent_count || 0;
              return (
                <div key={c.id} className="tp-tile-wrap">
                  <button
                    type="button"
                    className="tp-tile"
                    onClick={() => navigate(`/teacher/students?${rosterQuery(c.class_name, c.section)}`)}
                  >
                    <b>{c.label}</b>
                    <small>{n === 1 ? '1 student' : `${n} students`}</small>
                    {n > 0 && photos < n && (
                      <span className="tp-tag tp-tag-todo">
                        {n - photos === 1 ? '1 photo to take' : `${n - photos} photos to take`}
                      </span>
                    )}
                    {n > 0 && (
                      <span className={notSent ? 'tp-tag tp-tag-wait' : 'tp-tag tp-tag-sent'}>
                        {notSent ? `${notSent} not sent` : 'All sent'}
                      </span>
                    )}
                    {scope.allAccess && !scope.schoolId && <small>{c.branch_name || c.school_name}</small>}
                  </button>
                </div>
              );
            })}
          </div>
          <p className="tp-hint">Need another class or division? Call the ID office and we will add it.</p>
        </>
      ) : (
        <div className="tp-empty">
          <b>No classes yet</b>
          <p>
            The ID office adds your school's classes and divisions (1A, 1B and so on). Until then you can open a
            standard straight away:
          </p>
          <div className="tp-std-grid">
            {STANDARDS.map((s) => (
              <button key={s} type="button" className="tp-btn tp-btn-sm" onClick={() => navigate(`/teacher/students?${rosterQuery(s, '')}`)}>
                {standardLabel(s)}
              </button>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Students                                                            */
/* ------------------------------------------------------------------ */

type IdFilter = 'all' | 'not_sent' | 'sent';

function useStudentPages(cls: string, sec: string, q = '', idCard: IdFilter = 'all') {
  const scope = useScope();
  return useInfiniteQuery({
    queryKey: ['teacher-students', q, cls, sec, scope.schoolId, scope.branchId, idCard],
    initialPageParam: '',
    queryFn: ({ pageParam }) => {
      if (pageParam) return api<Page<TeacherStudent>>(pageParam);
      // Always sent: the live Worker gives lists with id_card to Django, which adds the Sent marker.
      const p = new URLSearchParams({ id_card: idCard });
      if (q.trim()) p.set('search', q.trim());
      if (cls && cls !== 'All') p.set('class', cls);
      if (sec.trim()) p.set('section', sec.trim().toUpperCase());
      if (scope.schoolId) p.set('school', scope.schoolId);
      if (scope.branchId) p.set('branch', scope.branchId);
      return api<Page<TeacherStudent>>(`/students/?${p.toString()}`);
    },
    getNextPageParam: (last) => nextPath(last.next),
  });
}

function ClassChips({ cls, sec, onChoose }: { cls: string; sec: string; onChoose: (c: string, s: string) => void }) {
  const { data } = useClasses();
  const saved = data?.results || [];
  const options = [
    { key: 'all', cls: 'All', sec: '', label: 'All' },
    ...(saved.length
      ? saved.map((c) => ({ key: c.id, cls: c.class_name, sec: c.section, label: c.label }))
      : STANDARDS.map((c) => ({ key: c, cls: c, sec: '', label: standardLabel(c) }))),
  ];
  return (
    <div className="tp-sections" role="group" aria-label="Class">
      {options.map((o) => (
        <button
          key={o.key}
          type="button"
          aria-pressed={toStandard(cls) === toStandard(o.cls) && sec === o.sec}
          onClick={() => onChoose(o.cls, o.sec)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

function SearchBox({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder: string }) {
  return (
    <label className="tp-search">
      <Search width={18} height={18} />
      <input value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} type="search" />
    </label>
  );
}

function StudentRows({
  pages,
  onOpen,
  emptyText,
  showMissing = true,
}: {
  pages: ReturnType<typeof useStudentPages>;
  onOpen: (s: TeacherStudent) => void;
  emptyText: string;
  showMissing?: boolean;
}) {
  const list = pages.data?.pages.flatMap((p) => p.results) || [];
  if (pages.isLoading) {
    return (
      <div className="tp-skeleton-list" role="status" aria-label="Loading students">
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} height="72px" />
        ))}
      </div>
    );
  }
  if (pages.isError) {
    return (
      <div className="tp-empty">
        <b>Could not load students</b>
        <p>Check the internet, then try again.</p>
        <button type="button" className="tp-btn tp-btn-sm" onClick={() => pages.refetch()}>Try again</button>
      </div>
    );
  }
  if (list.length === 0) {
    return (
      <div className="tp-empty">
        <b>No students here yet</b>
        <p>{emptyText}</p>
      </div>
    );
  }
  return (
    <>
      <div className="tp-list">
        {list.map((s) => {
          const missing = missingForIdCard(s);
          return (
            <button type="button" className={`tp-student tp-marked ${markLineClass(s.id_card_status)}`} key={s.id} onClick={() => onOpen(s)}>
              <IdCardMark status={s.id_card_status} />
              <StudentPhoto url={s.photo_url} name={s.name} size={44} />
              <span className="tp-student-body">
                <b>{s.name}</b>
                <small>
                  GR {s.gr_number || '-'} · {standardLabel(s.grade_name || s.class_name)} {s.section}
                </small>
                {showMissing &&
                  (missing.length === 0 ? (
                    <span className="tp-tag tp-tag-done">Form complete</span>
                  ) : (
                    <span className="tp-tag tp-tag-todo">Missing: {missing.join(', ')}</span>
                  ))}
              </span>
              <ChevronRight width={18} height={18} className="tp-chevron" />
            </button>
          );
        })}
      </div>
      {pages.hasNextPage && (
        <button
          type="button"
          className="tp-btn tp-btn-full tp-more"
          disabled={pages.isFetchingNextPage}
          onClick={() => pages.fetchNextPage()}
        >
          {pages.isFetchingNextPage ? 'Loading...' : 'Show more students'}
        </button>
      )}
    </>
  );
}

function useRosterParams() {
  const [searchParams, setSearchParams] = useSearchParams();
  const cls = searchParams.get('class') || 'All';
  const sec = searchParams.get('section') || '';
  const choose = (nextCls: string, nextSec: string) => {
    const next = new URLSearchParams(searchParams);
    if (nextCls === 'All') next.delete('class');
    else next.set('class', nextCls);
    if (nextSec) next.set('section', nextSec);
    else next.delete('section');
    setSearchParams(next, { replace: true });
  };
  return { cls, sec, choose };
}

function IdFilterChips({ value, onChange }: { value: IdFilter; onChange: (v: IdFilter) => void }) {
  const options: Array<[IdFilter, string]> = [
    ['all', 'Everyone'],
    ['not_sent', 'Not sent'],
    ['sent', 'Sent'],
  ];
  return (
    <div className="tp-sections tp-sections-sm" role="group" aria-label="ID card sent or not">
      {options.map(([v, label]) => (
        <button key={v} type="button" aria-pressed={value === v} onClick={() => onChange(v)}>
          {label}
        </button>
      ))}
    </div>
  );
}

function StudentsView() {
  const navigate = useNavigate();
  const { cls, sec, choose } = useRosterParams();
  const [q, setQ] = useState('');
  const [idFilter, setIdFilter] = useState<IdFilter>('all');
  const pages = useStudentPages(cls, sec, q, idFilter);
  const loaded = pages.data?.pages.flatMap((p) => p.results) || [];
  const total = pages.data?.pages[0]?.count ?? loaded.length;
  const complete = loaded.filter((s) => missingForIdCard(s).length === 0).length;

  return (
    <>
      <ScopePicker />
      <PageHead
        eyebrow="ID CARD FORMS"
        title={cls === 'All' ? 'All students' : `${standardLabel(cls)}${sec ? ` ${sec}` : ''}`}
        action={
          <Link className="tp-btn tp-btn-primary tp-btn-sm" to={`/teacher/student/new?${rosterQuery(cls, sec)}`}>
            + Add student
          </Link>
        }
      />
      <ClassChips cls={cls} sec={sec} onChoose={choose} />
      <IdFilterChips value={idFilter} onChange={setIdFilter} />
      <SearchBox value={q} onChange={setQ} placeholder="Search name or GR number" />
      {loaded.length > 0 && (
        <p className="tp-progress">
          {total} {total === 1 ? 'student' : 'students'}
          {loaded.length === total ? `, ${complete} ${complete === 1 ? 'form' : 'forms'} complete` : ''}. Tap a student to fill their form.
        </p>
      )}
      <StudentRows
        pages={pages}
        onOpen={(s) => navigate(`/teacher/student/${s.id}?${rosterQuery(cls, sec)}`)}
        emptyText={
          idFilter === 'not_sent'
            ? 'Every ID card here has been sent.'
            : idFilter === 'sent'
              ? 'No ID cards sent from here yet.'
              : 'Tap "+ Add student" to fill the first ID card form for this class.'
        }
      />
    </>
  );
}

function StudentFormPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const scope = useScope();
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const isNew = !id || id === 'new';
  const cls = toStandard(searchParams.get('class'));
  const sec = searchParams.get('section') || '';
  const [notice, setNotice] = useState<string>((location.state as { notice?: string } | null)?.notice || '');
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [removeError, setRemoveError] = useState('');

  const { data: student, isLoading, isError } = useQuery({
    queryKey: ['teacher-student', id],
    queryFn: () => api<TeacherStudent>(`/students/${id}/`),
    enabled: !isNew,
  });

  const rosterCls = cls || toStandard(student?.class_name);
  const rosterSec = sec || student?.section || '';
  const roster = useStudentPages(rosterCls, rosterSec);
  const others = roster.data?.pages.flatMap((p) => p.results) || [];
  const index = student ? others.findIndex((s) => s.id === student.id) : -1;
  const nextStudent = index >= 0 ? others[index + 1] : undefined;
  const back = `/teacher/students?${rosterQuery(rosterCls, rosterSec)}`;

  useEffect(() => {
    window.scrollTo(0, 0);
    setConfirmRemove(false);
    setRemoveError('');
  }, [id]);

  const sendOne = useMutation({
    mutationFn: () => idCardRequests.send([student!.id], ''),
    onSuccess: (req) => {
      queryClient.invalidateQueries({ queryKey: ['teacher-student', student!.id] });
      queryClient.invalidateQueries({ queryKey: ['teacher-students'] });
      queryClient.invalidateQueries({ queryKey: ['teacher-classes'] });
      queryClient.invalidateQueries({ queryKey: ['id-card-requests'] });
      setNotice(`ID card sent to the ID office (${req.request_number}).`);
      window.scrollTo(0, 0);
    },
    onError: (err: unknown) => setNotice(err instanceof ApiError ? err.message : 'Could not send. Check the internet and try again.'),
  });

  const remove = useMutation({
    mutationFn: () => api(`/students/${student!.id}/`, { method: 'DELETE' }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['teacher-students'] });
      queryClient.invalidateQueries({ queryKey: ['teacher-classes'] });
      navigate(back, { replace: true });
    },
    onError: (err: unknown) => setRemoveError(err instanceof ApiError ? err.message : 'Could not remove the student.'),
  });

  if (!isNew && isError) {
    return (
      <div className="tp-empty">
        <b>This student could not be opened</b>
        <p>They may have been removed, or belong to another school.</p>
        <Link className="tp-btn tp-btn-sm" to={back}>Back to the class</Link>
      </div>
    );
  }
  if (!isNew && (isLoading || !student)) {
    return (
      <div className="tp-skeleton-list" role="status" aria-label="Loading form">
        <Skeleton height="120px" />
        <Skeleton height="44px" />
        <Skeleton height="44px" />
        <Skeleton height="44px" />
      </div>
    );
  }

  return (
    <>
      <Link to={back} className="tp-back">
        <ArrowLeft width={18} height={18} /> Back to {rosterCls ? `${standardLabel(rosterCls)} ${rosterSec}`.trim() : 'students'}
      </Link>
      <PageHead eyebrow="ID CARD FORM" title={isNew ? 'Add a student' : student!.name} />

      {notice && <p className="tp-ok" role="status">{notice}</p>}

      {!isNew && (
        <div className={`tp-card-state ${markLineClass(student!.id_card_status)}`}>
          <IdCardMark status={student!.id_card_status} />
          <span>
            {student!.id_card_status === 'SENT'
              ? `ID card sent to the ID office${student!.id_card_sent_at ? ` on ${shortDate(student!.id_card_sent_at)}` : ''}. Changing the details below means it has to be sent again.`
              : 'ID card not sent yet. Fill the form, then send it.'}
          </span>
        </div>
      )}

      {!isNew && <TeacherIdCardPreview student={student!} />}

      <StudentForm
        key={student?.id || 'new'}
        student={isNew ? null : student}
        defaults={{ class_name: cls || undefined, section: sec || undefined }}
        schoolId={scope.schoolId}
        branchId={scope.branchId}
        onSaved={(saved, warning) => {
          queryClient.setQueryData(['teacher-student', saved.id], saved);
          queryClient.invalidateQueries({ queryKey: ['teacher-students'] });
          queryClient.invalidateQueries({ queryKey: ['teacher-classes'] });
          const left = missingForIdCard(saved);
          const msg =
            warning || (left.length ? `Saved. Still missing: ${left.join(', ')}.` : 'Saved. This form is complete.');
          setNotice(msg);
          window.scrollTo(0, 0);
          if (isNew) {
            navigate(`/teacher/student/${saved.id}?${rosterQuery(toStandard(saved.class_name), saved.section)}`, {
              replace: true,
              state: { notice: msg },
            });
          }
        }}
      />

      {!isNew && (
        <div className="tp-actions">
          {nextStudent && (
            <Link
              className="tp-btn tp-btn-primary"
              onClick={() => setNotice('')}
              to={`/teacher/student/${nextStudent.id}?${rosterQuery(rosterCls, rosterSec)}`}
            >
              Next student: {nextStudent.name}
            </Link>
          )}
          {student!.id_card_status !== 'SENT' && (
            <button type="button" className="tp-btn" disabled={sendOne.isPending} onClick={() => sendOne.mutate()}>
              {sendOne.isPending ? 'Sending...' : 'Send this ID card now'}
            </button>
          )}
          <Link
            className="tp-btn"
            onClick={() => setNotice('')}
            to={`/teacher/student/new?${rosterQuery(rosterCls, rosterSec)}`}
          >
            + Add another student to this class
          </Link>
          {!confirmRemove ? (
            <button type="button" className="tp-link-btn tp-danger" onClick={() => setConfirmRemove(true)}>
              Remove {student!.name} from the class list
            </button>
          ) : (
            <div className="tp-confirm">
              <p>
                Remove {student!.name}? They leave this class list and their ID card photo is deleted. Their past orders stay.
              </p>
              <div className="tp-row">
                <button type="button" className="tp-btn" onClick={() => setConfirmRemove(false)}>Keep</button>
                <button
                  type="button"
                  className="tp-btn tp-btn-danger"
                  disabled={remove.isPending}
                  onClick={() => remove.mutate()}
                >
                  {remove.isPending ? 'Removing...' : 'Remove'}
                </button>
              </div>
              {removeError && <p className="tp-error" role="alert">{removeError}</p>}
            </div>
          )}
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Sending ID cards to the ID office                                   */
/* ------------------------------------------------------------------ */

function SendView() {
  const queryClient = useQueryClient();
  const scope = useScope();
  const { cls, sec, choose } = useRosterParams();
  const [q, setQ] = useState('');
  const [picked, setPicked] = useState<Map<string, TeacherStudent>>(new Map());
  const [note, setNote] = useState('');
  const [sent, setSent] = useState<{ id: string; number: string; count: number } | null>(null);
  const [error, setError] = useState('');
  const pages = useStudentPages(cls, sec, q, 'not_sent');
  const shown = pages.data?.pages.flatMap((p) => p.results) || [];
  const total = pages.data?.pages[0]?.count ?? shown.length;
  const needsSchool = scope.allAccess && !scope.schoolId;
  const allShownPicked = shown.length > 0 && shown.every((s) => picked.has(s.id));

  const toggle = (s: TeacherStudent) => {
    setSent(null);
    setPicked((prev) => {
      const next = new Map(prev);
      if (next.has(s.id)) next.delete(s.id);
      else next.set(s.id, s);
      return next;
    });
  };
  const pickAllShown = () => {
    setSent(null);
    setPicked((prev) => {
      const next = new Map(prev);
      if (allShownPicked) shown.forEach((s) => next.delete(s.id));
      else shown.forEach((s) => next.set(s.id, s));
      return next;
    });
  };

  const send = useMutation({
    mutationFn: () => idCardRequests.send([...picked.keys()], note.trim()),
    onSuccess: (req) => {
      setError('');
      setSent({ id: req.id, number: req.request_number, count: req.student_count });
      setPicked(new Map());
      setNote('');
      queryClient.invalidateQueries({ queryKey: ['teacher-students'] });
      queryClient.invalidateQueries({ queryKey: ['teacher-student'] });
      queryClient.invalidateQueries({ queryKey: ['teacher-classes'] });
      queryClient.invalidateQueries({ queryKey: ['id-card-requests'] });
      window.scrollTo(0, 0);
    },
    onError: (err: unknown) => {
      setError(err instanceof ApiError ? err.message : 'Could not send. Check the internet and try again.');
      queryClient.invalidateQueries({ queryKey: ['teacher-students'] });
    },
  });

  const missingCount = [...picked.values()].filter((s) => missingForIdCard(s).length > 0).length;

  return (
    <>
      <ScopePicker />
      <PageHead eyebrow="SEND ID CARDS" title="Send to the ID office" />

      {sent && (
        <div className="tp-ok tp-sent-box" role="status">
          <b>
            {cardCount(sent.count)} sent ({sent.number}).
          </b>
          <span>Those students now show Sent. You can follow the request on the History tab.</span>
          <Link className="tp-btn tp-btn-sm" to={`/teacher/request/${sent.id}`}>See the request</Link>
        </div>
      )}

      {needsSchool ? (
        <div className="tp-empty">
          <b>Choose a school first</b>
          <p>Each request is for one school. Pick it at the top.</p>
        </div>
      ) : (
        <>
          <p className="tp-progress">
            Tick the students whose ID cards should be made, then send. There is nothing to pay here: the ID office
            will contact the school.
          </p>
          <ClassChips cls={cls} sec={sec} onChoose={choose} />
          <SearchBox value={q} onChange={setQ} placeholder="Search name or GR number" />

          {pages.isLoading ? (
            <div className="tp-skeleton-list" role="status" aria-label="Loading students">
              {[0, 1, 2, 3].map((i) => (
                <Skeleton key={i} height="64px" />
              ))}
            </div>
          ) : pages.isError ? (
            <div className="tp-empty">
              <b>Could not load students</b>
              <p>Check the internet, then try again.</p>
              <button type="button" className="tp-btn tp-btn-sm" onClick={() => pages.refetch()}>Try again</button>
            </div>
          ) : shown.length === 0 ? (
            <div className="tp-empty">
              <b>Nothing left to send here</b>
              <p>Every student in this list already shows Sent. New students and changed cards appear here.</p>
            </div>
          ) : (
            <>
              <div className="tp-pick-head">
                <span>
                  {countLabel(total, 'card')} not sent{cls !== 'All' ? ` in ${standardLabel(cls)}${sec ? ` ${sec}` : ''}` : ''}
                </span>
                <button type="button" className="tp-link-btn" onClick={pickAllShown}>
                  {allShownPicked ? 'Untick these' : `Tick all ${shown.length}`}
                </button>
              </div>
              <div className="tp-list">
                {shown.map((s) => {
                  const on = picked.has(s.id);
                  const missing = missingForIdCard(s);
                  return (
                    <label key={s.id} className={`tp-student tp-pick tp-marked tp-line-wait${on ? ' is-on' : ''}`}>
                      <input type="checkbox" checked={on} onChange={() => toggle(s)} />
                      <span className="tp-check" aria-hidden="true">{on && <Check width={16} height={16} />}</span>
                      <StudentPhoto url={s.photo_url} name={s.name} size={40} />
                      <span className="tp-student-body">
                        <b>{s.name}</b>
                        <small>
                          GR {s.gr_number || '-'} · {standardLabel(s.grade_name || s.class_name)} {s.section}
                        </small>
                        {missing.length > 0 && <span className="tp-tag tp-tag-todo">Missing: {missing.join(', ')}</span>}
                      </span>
                    </label>
                  );
                })}
              </div>
              {pages.hasNextPage && (
                <button
                  type="button"
                  className="tp-btn tp-btn-full tp-more"
                  disabled={pages.isFetchingNextPage}
                  onClick={() => pages.fetchNextPage()}
                >
                  {pages.isFetchingNextPage ? 'Loading...' : 'Show more students'}
                </button>
              )}
            </>
          )}

          {picked.size > 0 && (
            <section className="tp-form tp-send-form">
              <label className="tp-field">
                <span>Note for the ID office (optional)</span>
                <textarea
                  rows={2}
                  maxLength={1000}
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="For example: needed before 15 January"
                />
              </label>
              {missingCount > 0 && (
                <p className="tp-progress io-warn">
                  {missingCount === 1 ? '1 ticked student has' : `${missingCount} ticked students have`} details missing.
                  You can still send, but those cards may come out incomplete.
                </p>
              )}
            </section>
          )}
          {error && <p className="tp-error" role="alert">{error}</p>}

          <div className="tp-send-bar">
            <span>{picked.size === 0 ? 'No students ticked' : `${countLabel(picked.size, 'student')} ticked`}</span>
            <button
              type="button"
              className="tp-btn tp-btn-primary"
              disabled={picked.size === 0 || send.isPending}
              onClick={() => send.mutate()}
            >
              {send.isPending ? 'Sending...' : picked.size ? `Send ${cardCount(picked.size)}` : 'Send'}
            </button>
          </div>
        </>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* History                                                             */
/* ------------------------------------------------------------------ */

function HistoryView() {
  const scope = useScope();
  const navigate = useNavigate();
  const [showShop, setShowShop] = useState(false);
  const requests = useInfiniteQuery({
    queryKey: ['id-card-requests', 'teacher', scope.schoolId, scope.branchId],
    initialPageParam: '',
    queryFn: ({ pageParam }) => {
      if (pageParam) return idCardRequests.page(pageParam);
      const p: Record<string, string> = {};
      if (scope.schoolId) p.school = scope.schoolId;
      if (scope.branchId) p.branch = scope.branchId;
      return idCardRequests.list(p);
    },
    getNextPageParam: (last) => nextPath(last.next),
  });
  const list = requests.data?.pages.flatMap((p) => p.results) || [];

  return (
    <>
      <ScopePicker />
      <PageHead eyebrow="HISTORY" title="ID card requests" />
      {requests.isLoading ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading requests">
          {[0, 1, 2].map((i) => (
            <Skeleton key={i} height="76px" />
          ))}
        </div>
      ) : requests.isError ? (
        <div className="tp-empty">
          <b>Could not load requests</b>
          <p>Check the internet, then try again.</p>
          <button type="button" className="tp-btn tp-btn-sm" onClick={() => requests.refetch()}>Try again</button>
        </div>
      ) : list.length === 0 ? (
        <div className="tp-empty">
          <b>No requests sent yet</b>
          <p>When you send ID cards to the ID office, each request appears here with its progress.</p>
          <Link className="tp-btn tp-btn-sm" to="/teacher/orders">Send ID cards</Link>
        </div>
      ) : (
        <>
          <div className="tp-list">
            {list.map((r) => (
              <RequestRow key={r.id} req={r} showSchool={scope.allAccess && !scope.schoolId} onOpen={() => navigate(`/teacher/request/${r.id}`)} />
            ))}
          </div>
          {requests.hasNextPage && (
            <button
              type="button"
              className="tp-btn tp-btn-full tp-more"
              disabled={requests.isFetchingNextPage}
              onClick={() => requests.fetchNextPage()}
            >
              {requests.isFetchingNextPage ? 'Loading...' : 'Show older requests'}
            </button>
          )}
        </>
      )}

      <button type="button" className="tp-link-btn tp-shop-toggle" onClick={() => setShowShop((v) => !v)}>
        {showShop ? 'Hide earlier shop orders' : 'Show earlier shop orders'}
      </button>
      {showShop && <ShopOrders />}
    </>
  );
}

function RequestPage() {
  const { id } = useParams<{ id: string }>();
  return (
    <>
      <Link to="/teacher/history" className="tp-back">
        <ArrowLeft width={18} height={18} /> Back to history
      </Link>
      <PageHead eyebrow="ID CARD REQUEST" title="What was sent" />
      {id && <IdCardRequestView id={id} />}
    </>
  );
}

const ORDER_STATUS: Record<string, string> = {
  PLACED: 'Placed',
  PENDING: 'Placed',
  CONFIRMED: 'Confirmed',
  PROCESSING: 'Being made',
  PACKED: 'Packed',
  DISPATCHED: 'On the way',
  SHIPPED: 'On the way',
  DELIVERED: 'Delivered',
  CANCELLED: 'Cancelled',
  RETURNED: 'Returned',
  REFUNDED: 'Refunded',
};

const PAYMENT_STATUS: Record<string, string> = {
  PENDING: 'Not paid yet',
  AUTHORIZED: 'Payment checking',
  PAID: 'Paid',
  FAILED: 'Payment failed',
  REFUNDED: 'Refunded',
};

/** Orders placed through the shop before ID cards moved to requests. */
function ShopOrders() {
  const scope = useScope();
  const orders = useInfiniteQuery({
    queryKey: ['teacher-orders', scope.schoolId, scope.branchId],
    initialPageParam: '',
    queryFn: ({ pageParam }) => {
      if (pageParam) return api<Page<Order>>(pageParam);
      const p = new URLSearchParams();
      if (scope.schoolId) p.set('school', scope.schoolId);
      if (scope.branchId) p.set('branch', scope.branchId);
      return api<Page<Order>>(`/orders/?${p.toString()}`);
    },
    getNextPageParam: (last) => nextPath(last.next),
  });
  const list = orders.data?.pages.flatMap((p) => p.results) || [];

  if (orders.isLoading) {
    return (
      <div className="tp-skeleton-list" role="status" aria-label="Loading orders">
        {[0, 1].map((i) => (
          <Skeleton key={i} height="76px" />
        ))}
      </div>
    );
  }
  if (orders.isError) {
    return (
      <div className="tp-empty">
        <b>Could not load orders</b>
        <button type="button" className="tp-btn tp-btn-sm" onClick={() => orders.refetch()}>Try again</button>
      </div>
    );
  }
  if (list.length === 0) return <p className="tp-progress">No shop orders.</p>;
  return (
    <>
      <div className="tp-list">
        {list.map((o) => {
          const status = ORDER_STATUS[o.status] || o.status;
          const paid = PAYMENT_STATUS[o.payment_status] || o.payment_status;
          const done = o.status === 'DELIVERED';
          const stopped = ['CANCELLED', 'RETURNED', 'REFUNDED'].includes(o.status);
          return (
            <Link
              key={o.id}
              to={o.student ? `/teacher/student/${o.student}` : '/teacher/history'}
              className="tp-student tp-order-row"
            >
              <span className="tp-student-body">
                <b>{o.student_name || 'Student'}</b>
                <small>
                  {o.order_number} · {new Date(o.created_at).toLocaleDateString('en-IN', { day: 'numeric', month: 'short' })}
                </small>
                <span className={done ? 'tp-tag tp-tag-done' : stopped ? 'tp-tag tp-tag-stop' : 'tp-tag tp-tag-todo'}>
                  {status} · {paid}
                </span>
              </span>
              <strong className="tp-amount">{money(o.total)}</strong>
            </Link>
          );
        })}
      </div>
      {orders.hasNextPage && (
        <button
          type="button"
          className="tp-btn tp-btn-full tp-more"
          disabled={orders.isFetchingNextPage}
          onClick={() => orders.fetchNextPage()}
        >
          {orders.isFetchingNextPage ? 'Loading...' : 'Show older orders'}
        </button>
      )}
    </>
  );
}
