import type { IdCardStatus } from './idCardRequests';

/**
 * The bookmark on a student's row: amber "Not sent" until the teacher sends the
 * ID card to the ID office, green "Sent" after. Editing the card turns it amber again.
 */
export function IdCardMark({ status, className = '' }: { status?: IdCardStatus | null; className?: string }) {
  const sent = status === 'SENT';
  return (
    <span className={`tp-mark ${sent ? 'tp-mark-sent' : 'tp-mark-wait'} ${className}`.trim()}>
      {sent ? 'Sent' : 'Not sent'}
    </span>
  );
}

/** The coloured line down the left edge of a student row. */
export function markLineClass(status?: IdCardStatus | null) {
  return status === 'SENT' ? 'tp-line-sent' : 'tp-line-wait';
}
