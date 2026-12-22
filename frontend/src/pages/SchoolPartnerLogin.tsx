import { FormEvent, useEffect, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../auth';
import { confirmPasswordSetup, partnersApi, setStoredTokens } from '../api';
import { homeFor } from '../App';
import { Eye } from '../components/ui/icons';

export default function SchoolPartnerLogin() {
  const nav = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const setupToken = searchParams.get('setup_token') || '';
  const { user, signIn } = useAuth();

  const [loginId, setLoginId] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [forgotOpen, setForgotOpen] = useState(false);

  // First-login or setup-token password change
  const [needsChange, setNeedsChange] = useState(false);
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (user?.role === 'SCHOOL_PARTNER') {
      if (user.must_change_password) {
        setNeedsChange(true);
      } else {
        nav('/school/dashboard', { replace: true });
      }
    }
  }, [user, nav]);

  async function handleSignIn(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const signedIn = await signIn(loginId.trim(), password);
      if (signedIn.role !== 'SCHOOL_PARTNER') {
        nav(homeFor(signedIn.role, signedIn.city), { replace: true });
        return;
      }
      if (signedIn.must_change_password) {
        setNeedsChange(true);
        return;
      }
      nav('/school/dashboard', { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Invalid login ID or password.');
    } finally {
      setBusy(false);
    }
  }

  async function handleFirstLoginChange(e: FormEvent) {
    e.preventDefault();
    if (newPassword.length < 8) {
      setError('New password must be at least 8 characters.');
      return;
    }
    if (newPassword !== confirmPassword) {
      setError('Passwords do not match.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      if (setupToken) {
        const res = await confirmPasswordSetup(setupToken, newPassword);
        setNotice(`Password set for ${res.username}. Please sign in with your new password.`);
        setLoginId(res.username);
        setPassword('');
        setNewPassword('');
        setConfirmPassword('');
        searchParams.delete('setup_token');
        setSearchParams(searchParams, { replace: true });
      } else {
        const res = await partnersApi.changePassword(password, newPassword);
        await setStoredTokens({ access: res.access, refresh: res.refresh });
        setNeedsChange(false);
        if (document.documentElement.dataset.mobile) {
          (window as any).SchoolStoreSession?.postMessage('refresh');
        } else window.location.assign('/school/dashboard');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update password.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-page">
      <div className="login-art">
        <div className="login-art-bar">
          <span className="brand-mark">S</span>
        </div>
        <p>
          School Partner<br />
          <strong>Uniform Sales</strong> Portal.
        </p>
      </div>

      <div className="login-card">
        <div className="eyebrow">SCHOOLSTORE PARTNER PORTAL</div>
        <h1>{setupToken || needsChange ? 'Set your new password' : 'School Partner Login'}</h1>
        <p className="muted">
          {setupToken || needsChange
            ? 'Choose a strong password (at least 8 characters) before opening your dashboard.'
            : 'Monitor your school uniform sales and returns.'}
        </p>

        {notice && (
          <div className="login-current" role="status">
            <p>{notice}</p>
          </div>
        )}

        {setupToken || needsChange ? (
          <form onSubmit={handleFirstLoginChange} className="login-staff-form">
            <label>
              New password
              <input
                type={showPassword ? 'text' : 'password'}
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                minLength={8}
                placeholder="At least 8 characters"
                autoComplete="new-password"
                required
              />
            </label>
            <label>
              Confirm new password
              <input
                type={showPassword ? 'text' : 'password'}
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                minLength={8}
                placeholder="Re-enter new password"
                autoComplete="new-password"
                required
              />
            </label>
            <button
              type="button"
              className="link-button"
              onClick={() => setShowPassword((v) => !v)}
            >
              <Eye width={15} height={15} /> {showPassword ? 'Hide password' : 'Show password'}
            </button>
            {error && <div className="error">{error}</div>}
            <button className="primary full" disabled={busy}>
              {busy ? 'Saving…' : 'Save password and continue'} <span>→</span>
            </button>
          </form>
        ) : (
          <form onSubmit={handleSignIn} className="login-staff-form">
            <label>
              Login ID
              <input
                value={loginId}
                onChange={(e) => setLoginId(e.target.value)}
                placeholder="e.g. SCH-KVDEL-001"
                autoComplete="username"
                required
              />
            </label>
            <label>
              Password
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <input
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  type={showPassword ? 'text' : 'password'}
                  placeholder="Enter your password"
                  autoComplete="current-password"
                  style={{ flex: 1, minWidth: 0 }}
                  required
                />
                <button
                  type="button"
                  className="secondary"
                  onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? 'Hide password' : 'Show password'}
                  style={{ flex: '0 0 44px', width: 44, height: 44, display: 'grid', placeItems: 'center', padding: 0 }}
                >
                  <Eye width={16} height={16} />
                </button>
              </div>
            </label>
            {error && <div className="error">{error}</div>}
            <button className="primary full" disabled={busy}>
              {busy ? 'Signing in…' : 'Sign In'} <span>→</span>
            </button>
          </form>
        )}

        <button
          type="button"
          className="link-button"
          onClick={() => setForgotOpen((v) => !v)}
        >
          Forgot Password?
        </button>
        {forgotOpen && (
          <div className="login-current" role="status">
            <p className="muted" style={{ margin: 0 }}>
              For security, contact your SchoolStore State Admin or Owner to issue a single-use password reset link or temporary credential.
            </p>
          </div>
        )}

        <Link className="link-button" to={document.documentElement.dataset.mobile ? "/login" : "/"}>
          Back to main website
        </Link>
      </div>
    </div>
  );
}
