import { useState } from 'react';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { api, ApiError } from '../../api';
import {
  REQUEST_STATUS_TEXT,
  cardCount,
  idCardRequests,
  isPrintBusy,
  shortDate,
  type IdCardRequest,
  type Page,
} from './idCardRequests';
import { statusTagClass } from './IdCardRequestView';
import { downloadBatchPdf } from './idCardTemplates';
import { Download } from '../ui/icons';
import { Skeleton } from '../ui/Skeleton';
import './idCardTemplates.css';

const MAX_BATCH = 100;

function nextPath(next?: string | null) {
  if (!next) return undefined;
  const u = new URL(next, window.location.origin);
  return `${u.pathname}${u.search}`;
}

export function PrintingQueueView({ basePath }: { basePath: string }) {
  const queryClient = useQueryClient();
  const [school, setSchool] = useState('');
  const [classIndex, setClassIndex] = useState('');
  const [layout, setLayout] = useState<'a4' | 'cards'>('a4');
  const [selected, setSelected] = useState<string[]>([]);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const schoolsQ = useQuery({
    queryKey: ['io-schools-filter'],
    queryFn: () => api<Page<{ id: string; name: string; code: string }>>('/id-office/schools/?page_size=200'),
  });
  const classesQ = useQuery({
    queryKey: ['id-card-print-classes', school],
    queryFn: () => idCardRequests.printClasses(school),
  });
  const classes = classesQ.data?.results || [];
  const chosen = classIndex === '' ? undefined : classes[Number(classIndex)];
  const classFilter: Record<string, string> = chosen
    ? { ...(chosen.class_name && { class_name: chosen.class_name }), ...(chosen.section && { section: chosen.section }) }
    : {};

  const queue = useInfiniteQuery({
    queryKey: ['id-card-requests', 'printing-queue', school, classFilter],
    initialPageParam: '',
    queryFn: ({ pageParam }) =>
      pageParam
        ? idCardRequests.page(pageParam)
        : idCardRequests.list({ print_queue: '1', ...(school && { school }), ...classFilter }),
    getNextPageParam: (last) => nextPath(last.next),
    refetchInterval: (q) =>
      q.state.data?.pages.some((p) => p.results.some((r) => isPrintBusy(r.print_status))) ? 4000 : 20000,
  });
  const rows = queue.data?.pages.flatMap((p) => p.results) || [];
  const readyIds = rows.filter((r) => r.print_status === 'READY' && r.has_print_pdf).map((r) => r.id);
  // A request can stop being ready while the page is open.
  const picked = selected.filter((id) => readyIds.includes(id));
  const allPicked = readyIds.length > 0 && picked.length === Math.min(readyIds.length, MAX_BATCH);

  const fail = (fallback: string) => (err: unknown) => {
    setNotice('');
    setError(err instanceof ApiError || err instanceof Error ? err.message : fallback);
  };
  const done = (text: string) => {
    setError('');
    setNotice(text);
    queryClient.invalidateQueries({ queryKey: ['id-card-requests'] });
  };

  const generate = useMutation({
    mutationFn: (r: IdCardRequest) => idCardRequests.generatePdf(r.id),
    onSuccess: (r) =>
      done(r.print_status === 'READY' ? `The PDF of ${r.request_number} is ready.` : `The PDF of ${r.request_number} is not ready yet. See its status below.`),
    onError: fail('Could not make the PDF.'),
  });
  const start = useMutation({
    mutationFn: (r: IdCardRequest) => idCardRequests.setStatus(r.id, 'PRINTING'),
    onSuccess: (r) => done(`${r.request_number} moved to Printing.`),
    onError: fail('Could not save. Try again.'),
  });
  const single = useMutation({
    mutationFn: (r: IdCardRequest) => idCardRequests.downloadPdf(r),
    onError: fail('Could not download the PDF.'),
  });
  const batch = useMutation({
    mutationFn: () => downloadBatchPdf(picked, { layout, ...classFilter }),
    onSuccess: (r) => {
      setError('');
      setNotice(`Downloaded ${cardCount(r.cards)} on ${r.pages} ${r.pages === 1 ? 'page' : 'pages'}.`);
    },
    onError: fail('Could not make the combined PDF.'),
  });

  return (
    <div className="idt-root">
      <div className="tp-head">
        <div>
          <span className="eyebrow">PRINTING</span>
          <h1>Print PDFs</h1>
        </div>
      </div>

      <div className="idt-filters">
        <label className="tp-field">
          <span>School</span>
          <select value={school} onChange={(e) => { setSchool(e.target.value); setClassIndex(''); setSelected([]); }}>
            <option value="">All schools</option>
            {(schoolsQ.data?.results || []).map((s) => (
              <option key={s.id} value={s.id}>{s.name} ({s.code})</option>
            ))}
          </select>
        </label>
        <label className="tp-field">
          <span>Class</span>
          <select value={classIndex} onChange={(e) => { setClassIndex(e.target.value); setSelected([]); }}>
            <option value="">All classes and teachers</option>
            {classes.map((c, i) => (
              <option key={`${c.class_name}|${c.section}`} value={i}>
                {[c.class_name, c.section].filter(Boolean).join(' ') || 'No class'}
              </option>
            ))}
          </select>
        </label>
        <label className="tp-field">
          <span>Page layout</span>
          <select value={layout} onChange={(e) => setLayout(e.target.value as 'a4' | 'cards')}>
            <option value="a4">A4 sheets, many cards</option>
            <option value="cards">One card side per page</option>
          </select>
        </label>
      </div>

      <div className="idt-row idt-row-split">
        <label className="idt-check">
          <input
            type="checkbox"
            checked={allPicked}
            disabled={!readyIds.length}
            onChange={() => setSelected(allPicked ? [] : readyIds.slice(0, MAX_BATCH))}
          />
          Select all ready ({readyIds.length})
        </label>
        <button
          type="button"
          className="tp-btn tp-btn-primary tp-btn-sm"
          disabled={!picked.length || batch.isPending}
          onClick={() => batch.mutate()}
        >
          <Download width={15} height={15} /> {batch.isPending ? 'Making PDF...' : `Download together (${picked.length})`}
        </button>
      </div>
      {layout === 'a4' && (
        <p className="tp-hint">Print A4 sheets at 100% size, on both sides, turned on the left edge. Check one sheet first.</p>
      )}

      {notice && <p className="tp-ok" role="status">{notice}</p>}
      {error && <p className="tp-error" role="alert">{error}</p>}

      {queue.isLoading ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading print queue">
          <Skeleton height="72px" />
          <Skeleton height="72px" />
        </div>
      ) : queue.isError ? (
        <div className="tp-empty">
          <b>The print queue could not be loaded</b>
          <button type="button" className="tp-btn tp-btn-sm" onClick={() => queue.refetch()}>Try again</button>
        </div>
      ) : rows.length === 0 ? (
        <div className="tp-empty">
          <b>Nothing to print</b>
          <p>New student and teacher requests appear here until they are delivered.</p>
        </div>
      ) : (
        <div className="tp-list">
          {rows.map((r) => {
            const ready = readyIds.includes(r.id);
            const busy = isPrintBusy(r.print_status);
            return (
              <div key={r.id} className="tp-student idt-queue-row">
                <input
                  type="checkbox"
                  aria-label={`Select ${r.request_number}`}
                  checked={picked.includes(r.id)}
                  disabled={!ready || (picked.length >= MAX_BATCH && !picked.includes(r.id))}
                  onChange={() => setSelected(picked.includes(r.id) ? picked.filter((x) => x !== r.id) : [...picked, r.id])}
                />
                <div className="tp-student-body">
                  <b>
                    <Link to={`${basePath}/request/${r.id}`}>{r.request_number}</Link> · {r.school_name}
                  </b>
                  <small>
                    {r.teacher_card ? 'Teacher · ' : ''}
                    {cardCount(r.student_count)} · {shortDate(r.created_at)}
                    {r.template_version ? ` · Template v${r.template_version}` : ''}
                  </small>
                  {r.print_error && <small className="tp-error">{r.print_error}</small>}
                  {Boolean(r.print_metadata?.warning_count) && <small>{r.print_metadata!.warning_count} to check before printing</small>}
                  <span className="idt-row">
                    <span className={statusTagClass(r.status)}>{REQUEST_STATUS_TEXT[r.status]}</span>
                    <span className={`tp-tag ${ready ? 'tp-tag-done' : 'tp-tag-todo'}`}>
                      {r.print_status_label || r.print_status || 'Legacy'}
                    </span>
                  </span>
                </div>
                <div className="idt-row idt-queue-actions">
                  {ready && (
                    <button type="button" className="tp-btn tp-btn-sm" disabled={single.isPending} onClick={() => single.mutate(r)}>
                      <Download width={14} height={14} /> PDF
                    </button>
                  )}
                  {ready && r.status === 'NEW' && (
                    <button type="button" className="tp-btn tp-btn-sm" disabled={start.isPending} onClick={() => start.mutate(r)}>
                      Start printing
                    </button>
                  )}
                  {!ready && !busy && (
                    <button type="button" className="tp-btn tp-btn-sm" disabled={generate.isPending} onClick={() => generate.mutate(r)}>
                      {r.print_status === 'FAILED' ? 'Try again' : 'Generate PDF'}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
      {queue.hasNextPage && (
        <button type="button" className="tp-btn tp-btn-full tp-more" disabled={queue.isFetchingNextPage} onClick={() => queue.fetchNextPage()}>
          {queue.isFetchingNextPage ? 'Loading...' : 'Show more requests'}
        </button>
      )}
    </div>
  );
}
