import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError, sendForm } from '../../api';
import { compressImage } from '../../utils/imageCompression';
import { StudentPhoto } from '../teacher/StudentPhoto';
import { standardLabel } from '../teacher/StudentForm';
import { Skeleton } from '../ui/Skeleton';
import { Download } from '../ui/icons';
import {
  REQUEST_STATUS_TEXT,
  cardCount,
  idCardRequests,
  isPrintBusy,
  shortDate,
  type IdCardRequest,
  type IdCardRequestDetail,
  type RequestStatus,
} from './idCardRequests';
import { idCardTemplatesApi } from './idCardTemplates';
import { PrintPreview } from './PrintPreview';
import './idCardTemplates.css';

function MissingPhoto({student, batch, reload}: {student: string; batch: string; reload: () => void}) {
  const [file, setFile] = useState<File>();
  const [consent, setConsent] = useState(false);
  const save = useMutation({
    mutationFn: async () => {
      if (!file || !consent) throw new Error('Choose a photo and confirm consent.');
      const { blob } = await compressImage(file, 1200, 900_000, 0.85);
      const form = new FormData();
      form.append('photo', blob, 'id-card.jpg');
      form.append('request_id', batch);
      form.append('consent','1');
      await sendForm(`/id-office/students/${student}/photo/`,form);
    },
    onSuccess: reload,
  });
  return <details className="office-photo">
    <summary>Add missing photo</summary>
    <input type="file" aria-label="Choose ID photo" accept="image/jpeg,image/png,image/webp" disabled={save.isPending} onChange={e => {
      setFile(e.target.files?.[0]); setConsent(false); save.reset();
    }}/>
    <label><input type="checkbox" checked={consent} disabled={!file || save.isPending} onChange={e=>setConsent(e.target.checked)}/> Parent agreed to use this photo for the ID card.</label>
    <button className="tp-btn tp-btn-primary" type="button" disabled={!file || !consent || save.isPending || save.isSuccess} onClick={()=>save.mutate()}>
      {save.isPending ? 'Uploading…' : save.isSuccess ? 'Uploaded' : 'Upload photo'}
    </button>
    {save.isError && <p role="alert">{save.error instanceof ApiError ? save.error.message : 'Could not upload the image. Try a different photo.'}</p>}
  </details>;
}

const statusText = (status: string) => REQUEST_STATUS_TEXT[status as RequestStatus] || status;

export function statusTagClass(status: RequestStatus) {
  if (status === 'DELIVERED') return 'tp-tag tp-tag-done';
  if (status === 'CANCELLED') return 'tp-tag tp-tag-stop';
  return 'tp-tag tp-tag-todo';
}

/** One row in a list of requests (teacher history and ID office inbox). */
export function RequestRow({ req, showSchool, onOpen }: { req: IdCardRequest; showSchool?: boolean; onOpen: () => void }) {
  return (
    <button type="button" className="tp-student" onClick={onOpen}>
      <span className="tp-student-body">
        <b>{req.teacher_card && 'Teacher · '}{showSchool ? req.school_name : cardCount(req.student_count)}</b>
        <small>
          {req.request_number} · {shortDate(req.created_at)}
          {showSchool ? ` · ${cardCount(req.student_count)}` : ''}
          {req.sent_by_name ? ` · by ${req.sent_by_name}` : ''}
        </small>
        {showSchool && req.branch_name && <small>{req.branch_name}</small>}
        <span className={statusTagClass(req.status)}>{REQUEST_STATUS_TEXT[req.status]}</span>
      </span>
    </button>
  );
}

const NEXT_STEPS: Record<RequestStatus, Array<{ to: RequestStatus; label: string; primary?: boolean }>> = {
  NEW: [
    { to: 'PRINTING', label: 'Start printing', primary: true },
    { to: 'CANCELLED', label: 'Cancel request' },
  ],
  PRINTING: [
    { to: 'DELIVERED', label: 'Mark delivered', primary: true },
    { to: 'NEW', label: 'Back to received' },
  ],
  DELIVERED: [{ to: 'PRINTING', label: 'Back to printing' }],
  CANCELLED: [],
};

/** The print PDF of a request: its template, what is wrong with it, how it looks, and its older versions. */
function PrintOutput({
  req,
  onError,
  onNotice,
}: {
  req: IdCardRequestDetail;
  onError: (text: string) => void;
  onNotice: (text: string) => void;
}) {
  const queryClient = useQueryClient();
  const [templateId, setTemplateId] = useState('');
  const [reason, setReason] = useState('');
  const [showPreview, setShowPreview] = useState(false);
  const [showAllWarnings, setShowAllWarnings] = useState(false);
  const cardType = req.teacher_card ? 'TEACHER' : 'STUDENT';
  const cancelled = req.status === 'CANCELLED';
  const busy = isPrintBusy(req.print_status);
  const ready = req.print_status === 'READY' && Boolean(req.has_print_pdf);
  const needsReason = Boolean(req.print_version) && (req.status === 'PRINTING' || req.status === 'DELIVERED');
  const warnings = req.print_metadata?.warnings || [];
  const versions = req.print_versions || [];

  const templatesQ = useQuery({
    queryKey: ['id-card-templates', req.school, cardType],
    queryFn: () => idCardTemplatesApi.list({ school: req.school, card_type: cardType }),
    enabled: !cancelled,
  });
  // A draft can still change, so only locked versions can be printed.
  const templates = (templatesQ.data?.results || []).filter((t) => t.status !== 'DRAFT');

  const generate = useMutation({
    mutationFn: () =>
      idCardRequests.generatePdf(req.id, { templateId: templateId || undefined, reason: reason.trim() || undefined }),
    onSuccess: (updated) => {
      onError('');
      onNotice(updated.print_status === 'READY' ? `PDF version ${updated.print_version} is ready.` : '');
      setReason('');
      setTemplateId('');
      queryClient.setQueryData(['id-card-request', req.id], updated);
      queryClient.invalidateQueries({ queryKey: ['id-card-requests'] });
    },
    onError: (err: unknown) => {
      onNotice('');
      onError(err instanceof ApiError ? err.message : 'Could not make the PDF.');
    },
  });

  const downloadPdf = useMutation({
    mutationFn: (version?: number) => idCardRequests.downloadPdf(req, version),
    onError: (err: unknown) => onError(err instanceof Error ? err.message : 'Could not download the PDF.'),
  });

  return (
    <div className="tp-form" style={{ background: 'var(--paper)', padding: '10px 12px' }}>
      <div className="idt-row idt-row-split">
        <div>
          <b>Print PDF</b>
          <div className="tp-hint">
            {req.template_name ? `Template: ${req.template_name} (v${req.template_version})` : 'No template chosen yet'}
            {ready ? ` · ${req.print_page_count} pages · PDF version ${req.print_version}` : ''}
          </div>
        </div>
        <span className={`tp-tag ${ready ? 'tp-tag-done' : 'tp-tag-todo'}`}>
          {req.print_status_label || req.print_status || 'Legacy'}
        </span>
      </div>

      {busy && <p className="tp-hint" role="status">The PDF is being made. This page updates by itself.</p>}
      {req.print_error && <p className="tp-error" style={{ margin: 0 }}>{req.print_error}</p>}
      {cancelled && versions.length > 0 && (
        <p className="tp-hint">This request was cancelled, so its PDFs are locked.</p>
      )}
      {warnings.length > 0 && !cancelled && (
        <div className="idt-warn">
          <b>Check before printing ({req.print_metadata?.warning_count ?? warnings.length})</b>
          {(showAllWarnings ? warnings : warnings.slice(0, 5)).map((w) => (
            <div key={w}>{w}</div>
          ))}
          {warnings.length > 5 && (
            <button type="button" className="tp-link-btn" onClick={() => setShowAllWarnings((v) => !v)}>
              {showAllWarnings ? 'Show fewer' : 'Show all'}
            </button>
          )}
        </div>
      )}

      {ready && !cancelled && (
        <>
          <div className="idt-row">
            <button
              type="button"
              className="tp-btn tp-btn-primary tp-btn-sm"
              disabled={downloadPdf.isPending}
              onClick={() => downloadPdf.mutate(undefined)}
            >
              <Download width={14} height={14} /> {downloadPdf.isPending ? 'Downloading...' : 'Download PDF'}
            </button>
            <button type="button" className="tp-btn tp-btn-sm" aria-expanded={showPreview} onClick={() => setShowPreview((v) => !v)}>
              {showPreview ? 'Hide preview' : 'Preview cards'}
            </button>
          </div>
          {showPreview && <PrintPreview key={req.print_version} req={req} />}
        </>
      )}

      {!cancelled && !busy && (
        <>
          {templates.length > 0 && (
            <label className="tp-field">
              <span>Template for {ready ? 'a new version' : 'this PDF'}</span>
              <select value={templateId || req.template || ''} onChange={(e) => setTemplateId(e.target.value)}>
                {!req.template && <option value="">Active template</option>}
                {templates.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.name} (v{t.version}{t.is_active ? ', active' : ''})
                  </option>
                ))}
              </select>
            </label>
          )}
          {needsReason && (
            <label className="tp-field">
              <span>Why is a new version needed?</span>
              <input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} placeholder="For example: wrong colour on the first print" />
            </label>
          )}
          <button
            type="button"
            className="tp-btn tp-btn-sm"
            style={{ justifySelf: 'start' }}
            disabled={generate.isPending || (needsReason && !reason.trim())}
            onClick={() => generate.mutate()}
          >
            {generate.isPending ? 'Sending...' : req.print_status === 'FAILED' ? 'Try again' : req.print_version ? 'Make a new version' : 'Generate PDF'}
          </button>
        </>
      )}

      {!cancelled && versions.length > 1 && (
        <details>
          <summary>All PDF versions ({versions.length})</summary>
          <div style={{ display: 'grid', gap: 6, marginTop: 8 }}>
            {versions.map((v) => (
              <div key={v.version} className="idt-row idt-row-split">
                <small>
                  Version {v.version} · {shortDate(v.created_at)}
                  {v.template_version ? ` · template v${v.template_version}` : ''}
                  {v.printed_at ? ` · printed ${shortDate(v.printed_at)}` : ''}
                </small>
                {v.available ? (
                  <button type="button" className="tp-btn tp-btn-sm" disabled={downloadPdf.isPending} onClick={() => downloadPdf.mutate(v.version)}>
                    Download
                  </button>
                ) : (
                  <small>File deleted</small>
                )}
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

/**
 * A request with every student in it, as it was sent. The ID office (office=true)
 * also moves it along and downloads the printing list.
 */
export function IdCardRequestView({ id, office = false }: { id: string; office?: boolean }) {
  const queryClient = useQueryClient();
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmCancel, setConfirmCancel] = useState(false);
  const { data: req, isLoading, isError, error: loadError, refetch } = useQuery({
    queryKey: ['id-card-request', id],
    queryFn: () => idCardRequests.get(id),
    refetchInterval: (q) => {
      const r = q.state.data;
      if (!office || !r) return false;
      if (isPrintBusy(r.print_status)) return 3000;
      return r.notifications?.some((n) => n.status === 'QUEUED' || n.status === 'SENDING') ? 10000 : false;
    },
  });

  const retryEmail = useMutation({
    mutationFn: ({ eventId, force }: { eventId: string; force?: boolean }) =>
      idCardRequests.retryNotification(id, eventId, force),
    onSuccess: (updated) => {
      setError('');
      setNotice(`Email to ${updated.recipient_email}: ${updated.status_label}.`);
      void refetch();
    },
    onError: (err: unknown) => setError(err instanceof ApiError ? err.message : 'Could not retry email.'),
  });

  const move = useMutation({
    mutationFn: (to: RequestStatus) => idCardRequests.setStatus(id, to, note ?? undefined),
    onSuccess: (updated) => {
      setError('');
      setNotice('');
      setConfirmCancel(false);
      setNote(null);
      queryClient.setQueryData(['id-card-request', id], updated);
      queryClient.invalidateQueries({ queryKey: ['id-card-requests'] });
      queryClient.invalidateQueries({ queryKey: ['io-schools'] });
    },
    onError: (err: unknown) => setError(err instanceof ApiError ? err.message : 'Could not save. Check the internet and try again.'),
  });

  const csv = useMutation({
    mutationFn: () => idCardRequests.downloadCsv(req!),
    onError: () => setError('Could not download the list. Try again.'),
  });

  if (isError) {
    const refused = loadError instanceof ApiError && (loadError.status === 403 || loadError.status === 404);
    return (
      <div className="tp-empty">
        <b>This request could not be opened</b>
        <p>{refused ? 'It does not exist, or this account cannot see it.' : 'Check the internet, then try again.'}</p>
        <button type="button" className="tp-btn tp-btn-sm" onClick={() => refetch()}>Try again</button>
      </div>
    );
  }
  if (isLoading || !req) {
    return (
      <div className="tp-skeleton-list" role="status" aria-label="Loading request">
        <Skeleton height="96px" />
        <Skeleton height="72px" />
        <Skeleton height="72px" />
      </div>
    );
  }

  const changed = req.students.filter((s) => s.changed_since).length;

  return (
    <>
      <section className="tp-form io-summary">
        <div className="io-summary-top">
          <div>
            <span className="eyebrow">{req.request_number}</span>
            <b>{office ? req.school_name : cardCount(req.student_count)}</b>
            <small>
              {office ? `${cardCount(req.student_count)} · ` : ''}
              Sent {shortDate(req.created_at)}
              {req.sent_by_name ? ` by ${req.sent_by_name}` : ''}
              {req.branch_name ? ` · ${req.branch_name}` : ''}
            </small>
          </div>
          <span className={statusTagClass(req.status)}>{REQUEST_STATUS_TEXT[req.status]}</span>
        </div>
        {req.note && (
          <p className="io-note">
            <span>Teacher's note</span>
            {req.note}
          </p>
        )}
        {!office && req.office_note && (
          <p className="io-note">
            <span>Message from the ID office</span>
            {req.office_note}
          </p>
        )}
        {changed > 0 && (
          <p className="tp-progress io-warn">
            {changed === 1 ? '1 card was' : `${changed} cards were`} changed after sending.{' '}
            {office ? 'The teacher will send the new details again.' : 'Send them again from the Send tab.'}
          </p>
        )}

        {office && (
          <>
            <PrintOutput req={req} onError={setError} onNotice={setNotice} />

            <label className="tp-field">
              <span>Message to the teacher (optional)</span>
              <textarea
                rows={2}
                maxLength={1000}
                value={note ?? req.office_note}
                onChange={(e) => setNote(e.target.value)}
                placeholder="For example: ready on Friday, collect from the office"
              />
            </label>
            <div className="io-actions">
              {NEXT_STEPS[req.status].map((step) => {
                const blockedByPdf =
                  step.to === 'PRINTING' &&
                  req.status !== 'PRINTING' &&
                  req.print_status !== 'LEGACY' &&
                  req.print_status !== 'READY';
                return step.to === 'CANCELLED' && !confirmCancel ? (
                  <button key={step.to} type="button" className="tp-btn" onClick={() => setConfirmCancel(true)}>
                    {step.label}
                  </button>
                ) : (
                  <button
                    key={step.to}
                    type="button"
                    className={step.to === 'CANCELLED' ? 'tp-btn tp-btn-danger' : step.primary ? 'tp-btn tp-btn-primary' : 'tp-btn'}
                    disabled={move.isPending || blockedByPdf}
                    title={blockedByPdf ? 'Generate the print-ready PDF first.' : undefined}
                    onClick={() => move.mutate(step.to)}
                  >
                    {step.to === 'CANCELLED' ? (req.teacher_card ? 'Yes, cancel teacher card' : 'Yes, cancel. Students go back to Not sent') : step.label}
                  </button>
                );
              })}
              {note !== null && note !== req.office_note && (
                <button type="button" className="tp-btn" disabled={move.isPending} onClick={() => move.mutate(req.status)}>
                  Save message
                </button>
              )}
              <button type="button" className="tp-btn" disabled={csv.isPending} onClick={() => csv.mutate()}>
                <Download width={16} height={16} /> {csv.isPending ? 'Downloading...' : 'Download list'}
              </button>
            </div>
          </>
        )}
        {notice && <p className="tp-ok" role="status">{notice}</p>}
        {error && <p className="tp-error" role="alert">{error}</p>}
      </section>

      {office && req.notifications && req.notifications.length > 0 && (
        <section className="tp-form" style={{ marginBottom: 12 }}>
          <b style={{ fontSize: 13 }}>Confirmation emails</b>
          <div style={{ display: 'grid', gap: 6 }}>
            {req.notifications.map((n) => (
              <div key={n.id} style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: 8, fontSize: 13 }}>
                <span>
                  {n.recipient_email} ({n.recipient_role === 'OFFICE' ? 'ID Office' : n.recipient_role === 'TEACHER' ? 'Teacher' : 'School'})
                  {n.last_error ? ` · ${n.last_error}` : ''}
                </span>
                <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                  <span className={`tp-tag ${n.status === 'SENT' ? 'tp-tag-done' : 'tp-tag-todo'}`}>
                    {n.status_label}
                  </span>
                  {(n.status === 'FAILED' || n.status === 'AMBIGUOUS') && (
                    <button
                      type="button"
                      className="tp-btn tp-btn-sm"
                      disabled={retryEmail.isPending}
                      onClick={() => retryEmail.mutate({ eventId: n.id, force: n.status === 'AMBIGUOUS' })}
                    >
                      {n.status === 'AMBIGUOUS' ? 'Resend anyway' : 'Retry'}
                    </button>
                  )}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}

      {office && req.status_events && req.status_events.length > 0 && (
        <section className="tp-form" style={{ marginBottom: 12 }}>
          <b style={{ fontSize: 13 }}>Status history</b>
          <div style={{ display: 'grid', gap: 4, fontSize: 12, color: 'var(--ink-soft)' }}>
            {req.status_events.map((ev) => (
              <div key={ev.id}>
                {ev.from_status && ev.from_status !== ev.to_status ? `${statusText(ev.from_status)} to ` : ''}
                {statusText(ev.to_status)}
                {ev.changed_by_name ? ` by ${ev.changed_by_name}` : ''}
                {' · '}
                {shortDate(ev.created_at)}
                {ev.note ? ` · ${ev.note}` : ''}
              </div>
            ))}
          </div>
        </section>
      )}

      <div className="tp-list">
        {req.students.map((row) => {
          const d = row.details;
          return (
            <div key={row.id} className="tp-student io-card-row">
              <StudentPhoto url={row.photo_url} name={d.name} size={office ? 56 : 44} />
              <span className="tp-student-body">
                <b>{d.name}</b>
                <small>
                  {req.teacher_card ? ['Teacher', d.designation, d.employee_id].filter(Boolean).join(' · ')
                    : <>GR {d.gr_number || '-'} · {standardLabel(d.class_name)} {d.section}</>}
                </small>
                {d.card_number && <small>Unique ID · {d.card_number}</small>}
                {req.teacher_card && d.qualification && <small>Qualification · {d.qualification}</small>}
                {req.teacher_card && d.joining_date && (
                  <small>Joining date · {d.joining_date.split('-').reverse().join('/')}</small>
                )}
                {(d.father_name || d.father_mobile) && <small>Father · {[d.father_name,d.father_mobile].filter(Boolean).join(' · ')}</small>}
                {req.teacher_card && d.husband_name && <small>Husband · {d.husband_name}</small>}
                {(d.mother_name || d.mother_mobile) && <small>Mother · {[d.mother_name,d.mother_mobile].filter(Boolean).join(' · ')}</small>}
                {d.remark && <small>Remark · {d.remark}</small>}

                {office && (
                  <small>
                    {[
                      d.gender ? (d.gender.toUpperCase() === 'FEMALE' ? 'Girl' : 'Boy') : '',
                      d.date_of_birth ? `Born ${d.date_of_birth.split('-').reverse().join('/')}` : '',
                      d.blood_group ? `Blood ${d.blood_group}` : '',
                    ]
                      .filter(Boolean)
                      .join(' · ') || '-'}
                  </small>
                )}
                {office && (d.father_or_guardian_name || d.phone) && (
                  <small>{[d.father_or_guardian_name, d.phone].filter(Boolean).join(' · ')}</small>
                )}
                {office && d.address && <small>{d.address}</small>}
                {!row.photo_url && <span className="tp-tag tp-tag-todo">No photo</span>}
                {office && row.student && !row.photo_url && !row.changed_since && !d.has_photo &&
                  (req.status === 'NEW' || req.status === 'PRINTING') &&
                  <MissingPhoto student={row.student} batch={req.id} reload={()=>void refetch()} />}
                {row.changed_since && <span className="tp-tag tp-tag-todo">Changed after sending</span>}
              </span>
            </div>
          );
        })}
      </div>
    </>
  );
}
