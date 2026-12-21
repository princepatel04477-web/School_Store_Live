import { useState, type FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { upload, type User } from '../api';
import { useAuth } from '../auth';
import './teacherAccess.css';

type Setup = { pending: true; name: string; school: string };
type Session = { access: string; refresh: string; user: User };

export default function TeacherLogin() {
  const { acceptTeacher } = useAuth();
  const navigate = useNavigate();
  const [setup, setSetup] = useState<Setup>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    if (!(data.get('photo') as File | null)?.size) data.delete('photo');
    setBusy(true);
    setError('');
    try {
      const result = await upload<Setup | Session>('/auth/teacher-login/', data);
      if ('pending' in result) {
        setSetup(result);
      } else {
        await acceptTeacher(result);
        navigate('/teacher', { replace: true });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to sign in.');
    } finally {
      setBusy(false);
    }
  }

  return <main className="teacher-access">
    <form className="teacher-credentials card" onSubmit={submit}>
      <div className="eyebrow">SCHOOLSTORE / TEACHERS</div>
      <h1>{setup ? 'Complete your profile' : 'Teacher login'}</h1>
      <p>{setup ? setup.school : 'Use the six-digit ID and password from your school.'}</p>
      <label hidden={!!setup}>Teacher ID
        <input name="code" required inputMode="numeric" autoComplete="username" pattern="[0-9]{6}" maxLength={6} placeholder="6 digits" />
      </label>
      <label hidden={!!setup}>Password
        <input name="password" type="password" autoComplete="current-password" required />
      </label>
      {setup && <>
        <label>Full name<input name="full_name" autoComplete="name" defaultValue={setup.name} maxLength={150} required /></label>
        <label>Email (optional)<input name="email" type="email" autoComplete="email" /></label>
        <label>Photo (optional, up to 5 MB)<input name="photo" type="file" accept="image/*" /></label>
        <button type="button" className="secondary" onClick={() => { setSetup(undefined); setError(''); }}>Use another ID</button>
      </>}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary" disabled={busy}>{busy ? 'Please wait...' : setup ? 'Save and sign in' : 'Continue'}</button>
      <Link to="/login">Other sign-in options</Link>
    </form>
  </main>;
}
