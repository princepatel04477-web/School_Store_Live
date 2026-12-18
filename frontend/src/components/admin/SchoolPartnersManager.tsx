import { FormEvent, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { partnersApi, portalApi, type PartnerAccountRow } from '../../api';
import { useAuth } from '../../auth';
import '../teacher/teacher.css';
import './teacherControl.css';
import './partners.css';

export function SchoolPartnersManager() {
  const { user } = useAuth();
  const queryClient = useQueryClient();

  const [search, setSearch] = useState('');
  const [filterCity, setFilterCity] = useState('');
  const [filterSchool, setFilterSchool] = useState('');
  const [filterStatus, setFilterStatus] = useState('');

  // Create modal/form
  const [showCreate, setShowCreate] = useState(false);
  const [schoolSearch, setSchoolSearch] = useState('');
  const [schoolId, setSchoolId] = useState('');
  const [contactPerson, setContactPerson] = useState('');
  const [designation, setDesignation] = useState('');
  const [mobile, setMobile] = useState('');
  const [email, setEmail] = useState('');
  const [loginId, setLoginId] = useState('');
  const [isActive, setIsActive] = useState(true);

  const [oneTimeCreds, setOneTimeCreds] = useState<{
    schoolName: string;
    username: string;
    temporaryPassword: string;
    setupToken: string;
    expiresAt: string;
    kind: 'created' | 'reset';
  } | null>(null);
  const [copiedKey, setCopiedKey] = useState('');
  const [banner, setBanner] = useState('');
  const [errorMsg, setErrorMsg] = useState('');

  const { data: citiesData } = useQuery({
    queryKey: ['partner-mgr-cities'],
    queryFn: () => portalApi.cities({ page_size: '200' }),
  });
  const cities = citiesData?.results ?? [];

  const { data: schoolsData } = useQuery({
    queryKey: ['partner-mgr-schools'],
    queryFn: () => portalApi.schools({ page_size: '200' }),
  });
  const schools = useMemo(() => {
    const all = schoolsData?.results ?? [];
    if (user?.role === 'ADMIN' && user.city) {
      return all.filter((s) => s.city === user.city);
    }
    return all;
  }, [schoolsData, user]);

  const filteredSchoolsForPicker = useMemo(() => {
    const q = schoolSearch.trim().toLowerCase();
    if (!q) return schools;
    return schools.filter(
      (s) => s.name.toLowerCase().includes(q) || s.code.toLowerCase().includes(q)
    );
  }, [schools, schoolSearch]);

  const selectedSchoolObj = schools.find((s) => s.id === schoolId);

  const queryParams = useMemo(() => {
    const p: Record<string, string> = {};
    if (search.trim()) p.search = search.trim();
    if (filterCity) p.city = filterCity;
    if (filterSchool) p.school = filterSchool;
    if (filterStatus) p.is_active = filterStatus;
    return p;
  }, [search, filterCity, filterSchool, filterStatus]);

  const { data: accountsData, isLoading } = useQuery({
    queryKey: ['partner-accounts', queryParams],
    queryFn: () => partnersApi.accounts(queryParams),
  });
  const accounts = accountsData?.results ?? [];

  const handleGenerateLoginId = async () => {
    if (!schoolId) {
      setErrorMsg('Select a school first.');
      return;
    }
    setErrorMsg('');
    try {
      const res = await partnersApi.generateLoginId(schoolId);
      setLoginId(res.login_id);
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : 'Could not generate Login ID.');
    }
  };

  const createMutation = useMutation({
    mutationFn: () =>
      partnersApi.createAccount({
        school: schoolId,
        contact_person: contactPerson.trim(),
        designation: designation.trim(),
        mobile: mobile.trim(),
        email: email.trim(),
        username: loginId.trim() || undefined,
        is_active: isActive,
      }),
    onSuccess: (created) => {
      setErrorMsg('');
      setShowCreate(false);
      setContactPerson('');
      setDesignation('');
      setMobile('');
      setEmail('');
      setLoginId('');
      setOneTimeCreds({
        schoolName: created.school_name,
        username: created.username,
        temporaryPassword: created.temporary_password,
        setupToken: created.setup_token,
        expiresAt: created.credential_expires_at,
        kind: 'created',
      });
      queryClient.invalidateQueries({ queryKey: ['partner-accounts'] });
    },
    onError: (err: Error) => setErrorMsg(err.message || 'Could not create partner account.'),
  });

  const resetMutation = useMutation({
    mutationFn: (id: string) => partnersApi.resetCredentials(id),
    onSuccess: (res) => {
      setErrorMsg('');
      setOneTimeCreds({
        schoolName: res.school_name,
        username: res.username,
        temporaryPassword: res.temporary_password,
        setupToken: res.setup_token,
        expiresAt: res.credential_expires_at,
        kind: 'reset',
      });
      queryClient.invalidateQueries({ queryKey: ['partner-accounts'] });
    },
    onError: (err: Error) => setErrorMsg(err.message || 'Could not reset credentials.'),
  });

  const toggleActiveMutation = useMutation({
    mutationFn: (acc: PartnerAccountRow) => partnersApi.toggleActive(acc.id, !acc.is_active),
    onSuccess: (updated) => {
      setBanner(`${updated.username} is now ${updated.is_active ? 'active' : 'deactivated'}.`);
      queryClient.invalidateQueries({ queryKey: ['partner-accounts'] });
    },
    onError: (err: Error) => setErrorMsg(err.message || 'Could not update status.'),
  });

  const revokeMutation = useMutation({
    mutationFn: (id: string) => partnersApi.revokeSessions(id),
    onSuccess: (res) => setBanner(res.detail),
    onError: (err: Error) => setErrorMsg(err.message || 'Could not revoke sessions.'),
  });

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey(''), 2000);
    } catch {
      setBanner(text);
    }
  };

  const onCreateSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!schoolId || !contactPerson.trim()) {
      setErrorMsg('School and authorized contact person are required.');
      return;
    }
    createMutation.mutate();
  };

  return (
    <div className="panel-stack">
      <section className="panel-card">
        <div className="panel-card-head">
          <div>
            <h2>School Partners</h2>
            <p className="panel-sub">
              Create read-only School Partner logins for principals, trustees, and school accountants.
            </p>
          </div>
          <button
            type="button"
            className="panel-btn panel-btn-primary"
            onClick={() => {
              setShowCreate((v) => !v);
              setErrorMsg('');
            }}
          >
            {showCreate ? 'Close' : '+ Create School Login'}
          </button>
        </div>

        {oneTimeCreds && (
          <div className="tc-banner" role="status" style={{ marginTop: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
              <div>
                <strong>
                  {oneTimeCreds.kind === 'created' ? 'One-Time School Partner Credentials' : 'Credentials Reset (Previous Sessions Ended)'}
                </strong>
                <div style={{ marginTop: 6, fontSize: 13 }}>
                  <div>School: <strong>{oneTimeCreds.schoolName}</strong></div>
                  <div>Portal URL: <code>{window.location.origin}/school/login</code></div>
                  <div>Login ID: <code>{oneTimeCreds.username}</code></div>
                  <div>Temporary Password: <code>{oneTimeCreds.temporaryPassword}</code></div>
                  <div>Expires: {new Date(oneTimeCreds.expiresAt).toLocaleString('en-IN')}</div>
                  <div style={{ marginTop: 4 }}>Share securely once. The school user must change this password on first sign-in.</div>
                </div>
              </div>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <button type="button" className="panel-btn" onClick={() => void copyText('id', oneTimeCreds.username)}>
                  {copiedKey === 'id' ? 'Copied ID' : 'Copy Login ID'}
                </button>
                <button type="button" className="panel-btn" onClick={() => void copyText('pw', oneTimeCreds.temporaryPassword)}>
                  {copiedKey === 'pw' ? 'Copied Password' : 'Copy Password'}
                </button>
                <button type="button" className="panel-btn" onClick={() => setOneTimeCreds(null)}>
                  Dismiss
                </button>
              </div>
            </div>
          </div>
        )}

        {banner && <p className="tc-banner" role="status">{banner}</p>}
        {errorMsg && <p className="panel-error" role="alert">{errorMsg}</p>}

        {showCreate && (
          <form onSubmit={onCreateSubmit} className="tc-sub" style={{ marginTop: 16 }}>
            <h3>Create School Login</h3>
            <div className="panel-grid-2">
              <label className="tp-field">
                <span>Search School</span>
                <input
                  value={schoolSearch}
                  onChange={(e) => setSchoolSearch(e.target.value)}
                  placeholder="Filter by school name or code..."
                />
              </label>
              <label className="tp-field">
                <span>School *</span>
                <select value={schoolId} onChange={(e) => setSchoolId(e.target.value)} required>
                  <option value="">Choose school</option>
                  {filteredSchoolsForPicker.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name} ({s.code})
                    </option>
                  ))}
                </select>
              </label>
              <label className="tp-field">
                <span>School Code</span>
                <input value={selectedSchoolObj?.code || '-'} readOnly />
              </label>
              <label className="tp-field">
                <span>City</span>
                <input value={selectedSchoolObj?.city_name || '-'} readOnly />
              </label>
              <label className="tp-field">
                <span>Authorized Contact Person *</span>
                <input value={contactPerson} onChange={(e) => setContactPerson(e.target.value)} required placeholder="e.g. Dr. Meera Joshi" />
              </label>
              <label className="tp-field">
                <span>Designation</span>
                <input value={designation} onChange={(e) => setDesignation(e.target.value)} placeholder="e.g. Principal / Accountant" />
              </label>
              <label className="tp-field">
                <span>Mobile Number</span>
                <input value={mobile} onChange={(e) => setMobile(e.target.value)} placeholder="10-digit mobile" />
              </label>
              <label className="tp-field">
                <span>Email Address</span>
                <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="principal@school.edu.in" />
              </label>
              <label className="tp-field">
                <span>Login ID (auto-generated if blank)</span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <input value={loginId} onChange={(e) => setLoginId(e.target.value)} placeholder="SCH-KVDEL-001" style={{ flex: 1 }} />
                  <button type="button" className="panel-btn" onClick={() => void handleGenerateLoginId()}>
                    Generate Login ID
                  </button>
                </div>
              </label>
              <label className="tp-field">
                <span>Account Status</span>
                <select value={isActive ? '1' : '0'} onChange={(e) => setIsActive(e.target.value === '1')}>
                  <option value="1">Active</option>
                  <option value="0">Inactive</option>
                </select>
              </label>
            </div>
            <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
              <button type="submit" className="panel-btn panel-btn-primary" disabled={createMutation.isPending}>
                {createMutation.isPending ? 'Creating…' : 'Create Account'}
              </button>
              <button type="button" className="panel-btn" onClick={() => setShowCreate(false)}>
                Cancel
              </button>
            </div>
          </form>
        )}

        <div className="panel-filters" style={{ marginTop: 16 }}>
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search Login ID, contact, or school..."
            style={{ minWidth: 220 }}
          />
          {user?.role === 'BOSS' && (
            <select value={filterCity} onChange={(e) => setFilterCity(e.target.value)}>
              <option value="">All Cities</option>
              {cities.map((c) => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
            </select>
          )}
          <select value={filterSchool} onChange={(e) => setFilterSchool(e.target.value)}>
            <option value="">All Schools</option>
            {schools.map((s) => (
              <option key={s.id} value={s.id}>{s.name}</option>
            ))}
          </select>
          <select value={filterStatus} onChange={(e) => setFilterStatus(e.target.value)}>
            <option value="">All Statuses</option>
            <option value="true">Active</option>
            <option value="false">Inactive</option>
          </select>
        </div>

        {isLoading ? (
          <p className="panel-sub">Loading school partner accounts...</p>
        ) : accounts.length === 0 ? (
          <p className="panel-empty">No school partner accounts found.</p>
        ) : (
          <div style={{ overflowX: 'auto', marginTop: 12 }}>
            <div className="panel-table-wrap"><table className="panel-table">
              <thead>
                <tr>
                  <th>Login ID</th>
                  <th>School</th>
                  <th>Contact</th>
                  <th>Last Login</th>
                  <th>Status</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {accounts.map((acc) => (
                  <tr key={acc.id}>
                    <td><code>{acc.username}</code></td>
                    <td>
                      <strong>{acc.school_name}</strong>
                      <div className="panel-sub">{acc.school_code} · {acc.city_name}</div>
                    </td>
                    <td>
                      <div>{acc.contact_person}</div>
                      <div className="panel-sub">{acc.designation || '-'} {acc.mobile ? `· ${acc.mobile}` : ''}</div>
                    </td>
                    <td>{acc.last_login ? new Date(acc.last_login).toLocaleString('en-IN') : 'Never'}</td>
                    <td>
                      <span className={`panel-badge ${acc.is_active ? 'settled' : 'reversed'}`}>
                        {acc.is_active ? (acc.must_change_password ? 'Active (Temp PW)' : 'Active') : 'Inactive'}
                      </span>
                    </td>
                    <td style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                      <button type="button" className="panel-btn" onClick={() => resetMutation.mutate(acc.id)}>
                        Reset Credentials
                      </button>
                      <button type="button" className="panel-btn" onClick={() => toggleActiveMutation.mutate(acc)}>
                        {acc.is_active ? 'Deactivate' : 'Activate'}
                      </button>
                      <button type="button" className="panel-btn" onClick={() => revokeMutation.mutate(acc.id)}>
                        Revoke Sessions
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          </div>
        )}
      </section>
    </div>
  );
}
