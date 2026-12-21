import { useState, type FormEvent } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { api } from '../api';
import { useAuth } from '../auth';
import './teacherAccess.css';

type Teacher = { id: string; name: string; code: string; pending: boolean; active: boolean };
const path = '/auth/teacher-office/';

export default function TeacherOffice() {
  const { user } = useAuth();
  const [notice, setNotice] = useState('');
  const list = useQuery({ queryKey: ['teacher-office', user?.id], queryFn: () => api<Teacher[]>(path) });
  const update = useMutation({
    mutationFn: (teacher: Teacher) => api(path, {
      method: 'PATCH', body: JSON.stringify({ id: teacher.id, active: !teacher.active }),
    }),
    onSuccess: () => { void list.refetch(); },
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    setError('');
    setNotice('');
    setBusy(true);
    try {
      const result = await api<{code: string}>(path, {
        method: 'POST', body: JSON.stringify(Object.fromEntries(new FormData(form))),
      });
      form.reset();
      setNotice('Teacher ID ' + result.code + ' created. Share the ID and password privately.');
      void list.refetch();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to create teacher.');
    } finally {
      setBusy(false);
    }
  }

  return <>
    <div className="page-head"><div><h1>Teacher ID Card Office</h1>
      <p>Teachers sign in at <a href="/teacher/login" target="_blank" rel="noreferrer">Teacher login</a> and complete their profile on first use.</p>
    </div></div>
    <div className="teacher-office-grid">
      <form className="card teacher-credentials" onSubmit={create}>
        <h2>New teacher</h2>
        <label>Teacher name<input name="name" required maxLength={150} /></label>
        <label>Six-digit teacher ID<input name="code" required inputMode="numeric" pattern="[0-9]{6}" maxLength={6} autoComplete="off" /></label>
        <label>Set password<input name="password" type="password" required minLength={8} maxLength={128} autoComplete="new-password" placeholder="At least 8 characters" /></label>
        <button className="primary" disabled={busy}>{busy ? 'Creating...' : 'Create teacher ID'}</button>
        {notice && <p role="status">{notice}</p>}
        {error && <p role="alert" className="error">{error}</p>}
      </form>
      <section className="card">
        <div className="card-head"><h2>School teachers</h2></div>
        {list.isLoading && <p className="pad">Loading teachers...</p>}
        {(list.error || update.error) && <p className="error" role="alert">Could not load or update teachers. Please try again.</p>}
        {list.data?.length === 0 && <p className="pad">No teacher IDs issued yet.</p>}
        {list.data?.map(t => <div key={t.id} className="teacher-access-row">
          <div><strong>{t.name}</strong><br /><small>{t.code} / {!t.active ? 'Disabled' : t.pending ? 'Profile pending' : 'Active'}</small></div>
          <button className="secondary" disabled={update.isPending} onClick={() => update.mutate(t)}>{t.active ? 'Disable' : 'Enable'}</button>
        </div>)}
      </section>
    </div>
  </>;
}
