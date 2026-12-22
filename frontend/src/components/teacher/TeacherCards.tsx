import { useRef, useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { ApiError, sendForm, type User } from '../../api';
import { idCardRequests, type IdCardRequest } from '../idcard/idCardRequests';
import { RequestRow } from '../idcard/IdCardRequestView';
import { PortraitCapture } from '../idcard/PortraitCapture';

type Props = { user: User; school: string; branch: string };

const BLOOD_GROUPS = ['A+', 'A-', 'B+', 'B-', 'AB+', 'AB-', 'O+', 'O-'];

function formatDate(iso: string) {
  if (!iso) return '';
  const parts = iso.split('-');
  return parts.length === 3 ? `${parts[2]}/${parts[1]}/${parts[0]}` : iso;
}

export function TeacherCards({ user, school, branch }: Props) {
  const navigate = useNavigate();
  const cache = useQueryClient();
  const submittingRef = useRef(false);

  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const [name, setName] = useState([user.first_name, user.last_name].filter(Boolean).join(' '));
  const [designation, setDesignation] = useState('Teacher');
  const [employeeId, setEmployeeId] = useState('');
  const [phone, setPhone] = useState((user.phone || '').replace(/[^0-9]/g, '').slice(-10));
  const [bloodGroup, setBloodGroup] = useState('');
  const [joiningDate, setJoiningDate] = useState('');
  const [qualification, setQualification] = useState('');
  const [fatherName, setFatherName] = useState('');
  const [husbandName, setHusbandName] = useState('');
  const [remark, setRemark] = useState('');
  const [photoBlob, setPhotoBlob] = useState<Blob | null>(null);
  const [photoPreview, setPhotoPreview] = useState('');

  const history = useQuery({
    queryKey: ['id-card-requests', 'self', user.id, school, branch],
    queryFn: () => idCardRequests.list({ school, kind: 'teacher', ...(branch ? { branch } : {}) }),
  });
  const requests = history.data?.results || [];
  const pending = requests.some((r) => (r.branch || '') === branch && ['NEW', 'PRINTING'].includes(r.status));

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || submittingRef.current) return;
    setError('');
    if (!photoBlob) {
      setError('Take or upload a portrait photo before sending.');
      return;
    }
    if (!/^[0-9]{10}$/.test(phone.trim())) {
      setError('Mobile number must be 10 digits.');
      return;
    }

    const form = new FormData();
    form.set('school', school);
    if (branch) form.set('branch', branch);
    form.set('name', name.trim());
    form.set('designation', designation.trim());
    form.set('employee_id', employeeId.trim());
    form.set('phone', phone.trim());
    form.set('blood_group', bloodGroup);
    if (joiningDate) form.set('joining_date', joiningDate);
    form.set('qualification', qualification.trim());
    form.set('father_name', fatherName.trim());
    form.set('husband_name', husbandName.trim());
    form.set('remark', remark.trim());
    form.set('photo', photoBlob, 'portrait.jpg');

    submittingRef.current = true;
    setBusy(true);
    try {
      const result = await sendForm<IdCardRequest>('/id-card-requests/teacher/', form);
      void cache.invalidateQueries({ queryKey: ['id-card-requests'] });
      navigate('/teacher/cards/request/' + result.id);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not send your card. Check the photo and connection.');
    } finally {
      submittingRef.current = false;
      setBusy(false);
    }
  }

  if (editing) {
    return (
      <form className="tp-form" onSubmit={(e) => void submit(e)}>
        <h2>Add teacher</h2>
        <p className="tp-note">Use your own details. The ID office will receive your photo and card information.</p>

        <PortraitCapture
          label="Portrait photo"
          helperText="Plain background, face straight to the camera."
          required
          disabled={busy}
          onChange={(blob, preview) => {
            setPhotoBlob(blob);
            setPhotoPreview(preview);
            if (blob) setError('');
          }}
          onError={(msg) => setError(msg)}
        />

        <label className="tp-field">
          <span>Full name on card *</span>
          <input
            name="name"
            required
            maxLength={150}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        <div className="tp-family">
          <label className="tp-field">
            <span>Designation *</span>
            <input
              name="designation"
              required
              maxLength={100}
              value={designation}
              onChange={(e) => setDesignation(e.target.value)}
            />
          </label>
          <label className="tp-field">
            <span>Employee ID (optional)</span>
            <input
              name="employee_id"
              maxLength={50}
              value={employeeId}
              onChange={(e) => setEmployeeId(e.target.value)}
            />
          </label>
        </div>
        <div className="tp-family">
          <label className="tp-field">
            <span>Mobile number *</span>
            <input
              name="phone"
              required
              type="tel"
              inputMode="numeric"
              maxLength={10}
              pattern="[0-9]{10}"
              placeholder="10 digits"
              value={phone}
              onChange={(e) => setPhone(e.target.value.replace(/[^0-9]/g, '').slice(0, 10))}
            />
          </label>
          <label className="tp-field">
            <span>Blood group (optional)</span>
            <select name="blood_group" value={bloodGroup} onChange={(e) => setBloodGroup(e.target.value)}>
              <option value="">Choose</option>
              {BLOOD_GROUPS.map((g) => (
                <option key={g} value={g}>{g}</option>
              ))}
            </select>
          </label>
        </div>
        <div className="tp-family">
          <label className="tp-field">
            <span>Joining date (optional)</span>
            <input
              name="joining_date"
              type="date"
              min="1950-01-01"
              value={joiningDate}
              onChange={(e) => setJoiningDate(e.target.value)}
            />
          </label>
          <label className="tp-field">
            <span>Qualification (optional)</span>
            <input
              name="qualification"
              maxLength={150}
              placeholder="e.g. M.Sc., B.Ed."
              value={qualification}
              onChange={(e) => setQualification(e.target.value)}
            />
          </label>
        </div>
        <div className="tp-family">
          <label className="tp-field">
            <span>Father's name (optional)</span>
            <input
              name="father_name"
              maxLength={150}
              value={fatherName}
              onChange={(e) => setFatherName(e.target.value)}
            />
          </label>
          <label className="tp-field">
            <span>Husband's name (optional)</span>
            <input
              name="husband_name"
              maxLength={150}
              value={husbandName}
              onChange={(e) => setHusbandName(e.target.value)}
            />
          </label>
        </div>
        <label className="tp-field">
          <span>Remark (optional)</span>
          <textarea
            name="remark"
            rows={2}
            maxLength={500}
            value={remark}
            onChange={(e) => setRemark(e.target.value)}
          />
        </label>

        {/* Live preview of the details captured for the teacher ID card */}
        <section className="tp-card-preview" aria-label="Teacher card preview" style={{ padding: '12px' }}>
          <b style={{ fontSize: '13px', display: 'block', marginBottom: '8px', color: 'var(--brand)' }}>
            Card preview
          </b>
          <div style={{ display: 'flex', gap: '12px', alignItems: 'flex-start' }}>
            {photoPreview ? (
              <img
                src={photoPreview}
                alt="Teacher portrait preview"
                className="tp-photo"
                style={{ width: 64, height: 85 }}
              />
            ) : (
              <span className="tp-photo tp-photo-empty" style={{ width: 64, height: 85 }}>
                {(name || 'T').trim().charAt(0).toUpperCase()}
              </span>
            )}
            <div style={{ display: 'grid', gap: '2px', fontSize: '13px', minWidth: 0 }}>
              <b style={{ fontSize: '15px' }}>{name.trim() || 'Full Name'}</b>
              <span style={{ color: 'var(--ink-soft)' }}>
                {[designation.trim() || 'Teacher', employeeId.trim()].filter(Boolean).join(' · ')}
              </span>
              {qualification.trim() && <span>Qualification: {qualification.trim()}</span>}
              {joiningDate && <span>Joined: {formatDate(joiningDate)}</span>}
              {fatherName.trim() && <span>Father: {fatherName.trim()}</span>}
              {husbandName.trim() && <span>Husband: {husbandName.trim()}</span>}
              <span>
                {[phone.trim() ? `Ph: ${phone.trim()}` : '', bloodGroup ? `Blood: ${bloodGroup}` : '']
                  .filter(Boolean)
                  .join(' · ')}
              </span>
            </div>
          </div>
        </section>

        {error && <p className="tp-error" role="alert">{error}</p>}
        <button className="tp-btn tp-btn-primary tp-btn-full" disabled={busy}>
          {busy ? 'Sending...' : 'Send to ID office'}
        </button>
        <button
          type="button"
          className="tp-btn"
          disabled={busy}
          onClick={() => {
            setEditing(false);
            setError('');
          }}
        >
          Cancel
        </button>
      </form>
    );
  }

  return (
    <div className="tp-card-choices">
      {history.isLoading ? (
        <p role="status">Loading your cards...</p>
      ) : pending ? (
        <p className="tp-note">Your card is with the ID office. Open the request to see its status.</p>
      ) : (
        <button className="tp-btn tp-btn-primary" onClick={() => setEditing(true)}>
          + Add teacher
        </button>
      )}
      {history.isError && (
        <button className="tp-btn" onClick={() => void history.refetch()}>
          Retry loading requests
        </button>
      )}
      {requests.map((req) => (
        <RequestRow
          key={req.id}
          req={req}
          showSchool={false}
          onOpen={() => navigate('/teacher/cards/request/' + req.id)}
        />
      ))}
    </div>
  );
}
