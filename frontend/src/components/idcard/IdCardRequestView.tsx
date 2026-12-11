import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError } from '../../api';
import { StudentPhoto } from '../teacher/StudentPhoto';
import { standardLabel } from '../teacher/StudentForm';
import { Skeleton } from '../ui/Skeleton';
import { Download } from '../ui/icons';
import {
  REQUEST_STATUS_TEXT,
  cardCount,
  idCardRequests,
  shortDate,
  type IdCardRequest,
  type RequestStatus,
} from './idCardRequests';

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
        <b>{showSchool ? req.school_name : cardCount(req.student_count)}</b>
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

/**
 * A request with every student in it, as it was sent. The ID office (office=true)
 * also moves it along and downloads the printing list.
 */
export function IdCardRequestView({ id, office = false }: { id: string; office?: boolean }) {
  const queryClient = useQueryClient();
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [confirmCancel, setConfirmCancel] = useState(false);
  const { data: req, isLoading, isError, refetch } = useQuery({
    queryKey: ['id-card-request', id],
    queryFn: () => idCardRequests.get(id),
  });

  const move = useMutation({
    mutationFn: (to: RequestStatus) => idCardRequests.setStatus(id, to, note ?? undefined),
    onSuccess: (updated) => {
      setError('');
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
    return (
      <div className="tp-empty">
        <b>This request could not be opened</b>
        <p>Check the internet, then try again.</p>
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
              {NEXT_STEPS[req.status].map((step) =>
                step.to === 'CANCELLED' && !confirmCancel ? (
                  <button key={step.to} type="button" className="tp-btn" onClick={() => setConfirmCancel(true)}>
                    {step.label}
                  </button>
                ) : (
                  <button
                    key={step.to}
                    type="button"
                    className={step.to === 'CANCELLED' ? 'tp-btn tp-btn-danger' : step.primary ? 'tp-btn tp-btn-primary' : 'tp-btn'}
                    disabled={move.isPending}
                    onClick={() => move.mutate(step.to)}
                  >
                    {step.to === 'CANCELLED' ? 'Yes, cancel. Students go back to Not sent' : step.label}
                  </button>
                ),
              )}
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
        {error && <p className="tp-error" role="alert">{error}</p>}
      </section>

      <div className="tp-list">
        {req.students.map((row) => {
          const d = row.details;
          return (
            <div key={row.id} className="tp-student io-card-row">
              <StudentPhoto url={row.photo_url} name={d.name} size={office ? 56 : 44} />
              <span className="tp-student-body">
                <b>{d.name}</b>
                <small>
                  GR {d.gr_number || '-'} · {standardLabel(d.class_name)} {d.section}
                </small>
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
                {!d.has_photo && <span className="tp-tag tp-tag-todo">No photo</span>}
                {row.changed_since && <span className="tp-tag tp-tag-todo">Changed after sending</span>}
              </span>
            </div>
          );
        })}
      </div>
    </>
  );
}
