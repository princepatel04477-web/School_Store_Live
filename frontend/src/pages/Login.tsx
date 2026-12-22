import { FormEvent, useEffect, useRef, useState, type ClipboardEvent, type KeyboardEvent } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../auth';
import { homeFor } from '../App';
import { ApiError, auth as authApi, confirmPasswordSetup, logout } from '../api';
import { useLang, type MessageKey } from '../i18n';
import { parseIndianPhone, sanitizePhoneInput } from '../utils/phone';
import { hasStoreHistory } from '../components/BackButton';
import { ArrowLeft } from '../components/ui/icons';
import '@fontsource/baloo-2/400.css';
import '@fontsource/baloo-2/500.css';
import '@fontsource/baloo-2/600.css';
import '@fontsource/baloo-2/700.css';
import '@fontsource/baloo-2/800.css';
import './login.css';

const ROLE_LABEL: Record<string, string> = {
  BOSS: 'Owner',
  ADMIN: 'State admin',
  SCHOOL_ADMIN: 'School admin',
  TEACHER: 'Teacher',
  PARENT: 'Parent',
  RETAILER: 'Shop',
};

const FLOATING_SCHOOL_EMOJIS = [
  { glyph: '🎒', className: 'is-1' },
  { glyph: '📚', className: 'is-2' },
  { glyph: '✏️', className: 'is-3' },
  { glyph: '👕', className: 'is-4' },
  { glyph: '🪪', className: 'is-5' },
  { glyph: '👟', className: 'is-6' },
  { glyph: '📏', className: 'is-7' },
] as const;

type CardView = 'phone' | 'otp' | 'password' | 'register' | 'staff';

const RESEND_SECONDS = 30;
const USER_ID_RE = /^(?=.*[a-z])[a-z0-9._]{4,30}$/;
const MIN_PASSWORD = 6;

function sendOtpError(err: unknown): MessageKey {
  if (!(err instanceof ApiError)) return 'err.offline';
  if (err.data.code === 'sms_unavailable') return 'signin.smsOff';
  if (err.data.code === 'sms_failed') return 'signin.smsFailed';
  if (err.status === 429) return 'signin.tooMany';
  if (err.status === 400) return 'co.err.mobile';
  return 'signin.sendFailed';
}

function registerError(err: unknown): MessageKey {
  if (!(err instanceof ApiError)) return 'err.offline';
  if (err.status === 429) return 'signin.tooMany';
  const field = (name: string) => {
    const v = err.data[name];
    return Array.isArray(v) ? String(v[0] ?? '') : typeof v === 'string' ? v : '';
  };
  if (field('phone')) return /exist/i.test(field('phone')) ? 'signin.phoneTaken' : 'co.err.mobile';
  if (field('username')) return /taken|exist/i.test(field('username')) ? 'signin.idTaken' : 'signin.errUserId';
  if (field('password')) return 'signin.errPassword';
  return 'signin.createFailed';
}

function formatCountdown(seconds: number): string {
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${mins}:${String(secs).padStart(2, '0')}`;
}

/**
 * Login page: refined neo-brutalist layout with inline OTP, user ID + password,
 * parent account creation, and staff sign-in inside one card.
 */
export default function Login() {
  const nav = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const setupToken = searchParams.get('setup_token') || '';
  const { user, signIn, signUp, signInWithOtp } = useAuth();
  const { t } = useLang();

  const [view, setView] = useState<CardView>(() =>
    document.documentElement.dataset.workspace === 'staff' ? 'staff' : 'phone'
  );
  const [phone, setPhone] = useState('');
  const [otpDigits, setOtpDigits] = useState<string[]>(['', '', '', '', '', '']);
  const [testCode, setTestCode] = useState<string | null>(null);
  const [resendIn, setResendIn] = useState(0);

  // User ID + password / Create account
  const [loginId, setLoginId] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [fullName, setFullName] = useState('');
  const [userId, setUserId] = useState('');
  const [phoneTaken, setPhoneTaken] = useState(false);

  // Staff sign-in & password setup token
  const [staffLogin, setStaffLogin] = useState('');
  const [staffPassword, setStaffPassword] = useState('');
  const [showStaffPassword, setShowStaffPassword] = useState(false);
  const [setupPassword, setSetupPassword] = useState('');
  const [setupConfirm, setSetupConfirm] = useState('');
  const [setupNotice, setSetupNotice] = useState('');

  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const otpRefs = useRef<(HTMLInputElement | null)[]>([]);
  const canGoBack = hasStoreHistory();

  const parsedPhone = parseIndianPhone(phone);
  const digits = parsedPhone.digits;
  const phoneValid = parsedPhone.valid;
  const otpCode = otpDigits.join('');

  useEffect(() => {
    if (resendIn <= 0) return;
    const timer = window.setTimeout(() => setResendIn((s) => s - 1), 1000);
    return () => window.clearTimeout(timer);
  }, [resendIn]);

  // Android Chrome WebOTP autofill
  useEffect(() => {
    if (view !== 'otp' || testCode || !('OTPCredential' in window)) return;
    const ac = new AbortController();
    (navigator.credentials as unknown as { get?: (opts: unknown) => Promise<{ code?: string } | null> })
      ?.get?.({ otp: { transport: ['sms'] }, signal: ac.signal })
      .then((cred) => {
        const clean = (cred?.code || '').replace(/\D/g, '').slice(0, 6);
        if (clean.length === 6) {
          setOtpDigits(clean.split(''));
        }
      })
      .catch(() => {});
    return () => ac.abort();
  }, [view, testCode]);

  function switchView(next: CardView) {
    setError('');
    setPhoneTaken(false);
    setShowPassword(false);
    setShowStaffPassword(false);
    setView(next);
  }

  async function submitSetup(e: FormEvent) {
    e.preventDefault();
    if (setupPassword.length < 8) {
      setError('Password must be at least 8 characters.');
      return;
    }
    if (setupPassword !== setupConfirm) {
      setError('Passwords do not match.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      const res = await confirmPasswordSetup(setupToken, setupPassword);
      setSetupNotice(`Password set for ID ${res.username}. Please sign in below.`);
      setStaffLogin(res.username);
      setView('staff');
      setSetupPassword('');
      setSetupConfirm('');
      searchParams.delete('setup_token');
      setSearchParams(searchParams, { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Setup link is invalid or expired.');
    } finally {
      setBusy(false);
    }
  }

  async function sendOtp(e?: FormEvent) {
    e?.preventDefault();
    if (!phoneValid || busy) {
      if (!phoneValid) setError(t('co.err.mobile'));
      return;
    }
    setBusy(true);
    setError('');
    try {
      const res = await authApi.sendOtp(digits);
      setTestCode(res.otp_debug ?? null);
      setOtpDigits(['', '', '', '', '', '']);
      setView('otp');
      setResendIn(RESEND_SECONDS);
      window.setTimeout(() => otpRefs.current[0]?.focus(), 60);
    } catch (err) {
      setError(t(sendOtpError(err)));
    } finally {
      setBusy(false);
    }
  }

  async function verifyOtpCode(codeToVerify = otpCode) {
    if (codeToVerify.length !== 6 || busy) return;
    setBusy(true);
    setError('');
    try {
      const { user: signedIn } = await signInWithOtp(digits, codeToVerify);
      nav(homeFor(signedIn.role, signedIn.city), { replace: true });
    } catch (err) {
      let message: MessageKey = 'err.offline';
      if (err instanceof ApiError) {
        if (err.status === 400) message = 'signin.wrongOtp';
        else if (err.status === 429) message = 'signin.tooMany';
        else message = 'signin.verifyFailed';
      }
      setError(t(message));
      setOtpDigits(['', '', '', '', '', '']);
      window.setTimeout(() => otpRefs.current[0]?.focus(), 20);
    } finally {
      setBusy(false);
    }
  }

  function handleOtpChange(index: number, raw: string) {
    const clean = raw.replace(/\D/g, '');
    if (!clean) {
      setOtpDigits((prev) => {
        const next = [...prev];
        next[index] = '';
        return next;
      });
      return;
    }
    if (clean.length > 1) {
      const next = [...otpDigits];
      const slice = clean.slice(0, 6 - index).split('');
      slice.forEach((ch, offset) => {
        next[index + offset] = ch;
      });
      setOtpDigits(next);
      const focusIdx = Math.min(5, index + slice.length);
      otpRefs.current[focusIdx]?.focus();
      return;
    }
    setOtpDigits((prev) => {
      const next = [...prev];
      next[index] = clean;
      return next;
    });
    if (index < 5) {
      otpRefs.current[index + 1]?.focus();
    }
  }

  function handleOtpKeyDown(index: number, e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'Backspace' && !otpDigits[index] && index > 0) {
      e.preventDefault();
      setOtpDigits((prev) => {
        const next = [...prev];
        next[index - 1] = '';
        return next;
      });
      otpRefs.current[index - 1]?.focus();
    } else if (e.key === 'ArrowLeft' && index > 0) {
      e.preventDefault();
      otpRefs.current[index - 1]?.focus();
    } else if (e.key === 'ArrowRight' && index < 5) {
      e.preventDefault();
      otpRefs.current[index + 1]?.focus();
    }
  }

  function handleOtpPaste(e: ClipboardEvent<HTMLInputElement>) {
    const pasted = e.clipboardData.getData('text').replace(/\D/g, '').slice(0, 6);
    if (!pasted) return;
    e.preventDefault();
    const padded = Array.from({ length: 6 }, (_, i) => pasted[i] || '');
    setOtpDigits(padded);
    const focusIdx = Math.min(5, Math.max(0, pasted.length - 1));
    otpRefs.current[focusIdx]?.focus();
  }

  async function submitPassword(e: FormEvent) {
    e.preventDefault();
    const id = loginId.trim();
    if (!id || !password || busy) return;
    setBusy(true);
    setError('');
    try {
      const signedIn = await signIn(id, password);
      nav(homeFor(signedIn.role, signedIn.city), { replace: true });
    } catch (err) {
      let message: MessageKey = 'err.offline';
      if (err instanceof ApiError) {
        if (err.status === 429) message = 'signin.tooMany';
        else if (err.status === 400 || err.status === 401) message = 'signin.wrongPassword';
        else message = 'signin.verifyFailed';
      }
      setError(t(message));
    } finally {
      setBusy(false);
    }
  }

  async function submitRegister(e: FormEvent) {
    e.preventDefault();
    if (busy) return;
    if (fullName.trim().length < 2) return setError(t('signin.errName'));
    if (!phoneValid) return setError(t('co.err.mobile'));
    if (!USER_ID_RE.test(userId)) return setError(t('signin.errUserId'));
    if (password.length < MIN_PASSWORD) return setError(t('signin.errPassword'));

    setBusy(true);
    setError('');
    setPhoneTaken(false);
    const [first, ...rest] = fullName.trim().split(/\s+/);
    try {
      const signedIn = await signUp({
        phone: digits,
        username: userId,
        password,
        first_name: first,
        last_name: rest.join(' '),
      });
      nav(homeFor(signedIn.role, signedIn.city), { replace: true });
    } catch (err) {
      const message = registerError(err);
      setPhoneTaken(message === 'signin.phoneTaken');
      setError(t(message));
    } finally {
      setBusy(false);
    }
  }

  async function submitStaff(e: FormEvent) {
    e.preventDefault();
    if (!staffLogin.trim() || !staffPassword.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const signedIn = await signIn(staffLogin.trim(), staffPassword.trim());
      nav(homeFor(signedIn.role, signedIn.city), { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Please try again');
    } finally {
      setBusy(false);
    }
  }

  const displayName = user
    ? [user.first_name, user.last_name].filter(Boolean).join(' ') || user.phone || user.username
    : '';

  const isUserIdMode = view === 'password' || view === 'register';

  const preview = Boolean(document.documentElement.dataset.mobile);
  const headingText =
    setupToken
      ? 'Choose your password'
      : view === 'staff'
      ? 'Staff sign in'
      : view === 'register'
      ? 'Create account'
      : 'Sign in';

  const subText =
    setupToken
      ? 'You will use it with your user ID to sign in.'
      : view === 'staff'
      ? 'For school admins, teachers, and retail partners.'
      : view === 'password'
      ? 'Use your SchoolStore user ID and password.'
      : view === 'register'
      ? 'Pick a user ID and password for your parent account.'
      : preview
      ? view === 'otp' ? 'Enter the code sent to your mobile number.' : 'Use a mobile OTP or your user ID and password.'
      : "Use your mobile number. New here? We'll create your account automatically.";

  return (
    <div className="login-nb-page">
      {/* Left 45% Panel */}
      <aside className="login-nb-left" aria-label="SchoolStore overview">
        <div className="login-nb-floaters" aria-hidden="true">
          {FLOATING_SCHOOL_EMOJIS.map((item) => (
            <span key={item.className} className={`login-nb-floater ${item.className}`}>
              {item.glyph}
            </span>
          ))}
        </div>

        <div className="login-nb-brand-row">
          {canGoBack && (
            <button
              type="button"
              className="login-nb-back"
              aria-label="Go back"
              onClick={() => nav(-1)}
            >
              <ArrowLeft width={18} height={18} strokeWidth={2} />
            </button>
          )}
          <Link to="/" className="login-nb-logo-link">
            <span className="login-nb-mark" aria-hidden="true">S</span>
            <span className="login-nb-wordmark">SchoolStore</span>
          </Link>
        </div>

        <div className="login-nb-hero">
          <h2 className="login-nb-headline">
            Everything your <span className="login-nb-highlight">school day</span> needs.
          </h2>
          <div className="login-nb-chips" aria-label="Featured categories">
            <span className="login-nb-chip"><span className="login-nb-emoji" aria-hidden="true">👕</span>Uniforms</span>
            <span className="login-nb-chip"><span className="login-nb-emoji" aria-hidden="true">🪪</span>ID Cards</span>
            <span className="login-nb-chip"><span className="login-nb-emoji" aria-hidden="true">✏️</span>Stationery</span>
          </div>
        </div>

        <p className="login-nb-trust">
          <span className="login-nb-emoji" aria-hidden="true">🏫</span>
          Trusted by schools across India
        </p>
      </aside>

      {/* Right 55% Panel */}
      <main className="login-nb-right">
        <div className="login-nb-container">
          {user && (
            <div className="login-nb-session-bar" role="status">
              <span className="login-nb-session-text">
                Signed in as <strong>{displayName}</strong> ({ROLE_LABEL[user.role] ?? user.role})
              </span>
              <span className="login-nb-session-actions">
                <button
                  type="button"
                  className="login-nb-session-continue"
                  onClick={() => nav(homeFor(user.role, user.city))}
                >
                  Continue →
                </button>
                <button
                  type="button"
                  className="login-nb-session-signout"
                  onClick={() => logout()}
                >
                  Sign out
                </button>
              </span>
            </div>
          )}

          {document.documentElement.dataset.mobile && <div className="preview-brand">
            <strong>SchoolStore</strong><span>School uniforms &amp; essentials</span>
          </div>}
          <p className="login-nb-eyebrow">WELCOME TO SCHOOLSTORE</p>
          {preview && !setupToken && view !== 'staff' && (
            <div className="preview-account" role="group" aria-label="Parent account">
              <button type="button" disabled={busy} aria-pressed={view !== 'register'}
                onClick={() => view === 'register' && switchView('phone')}>Sign in</button>
              <button type="button" disabled={busy} aria-pressed={view === 'register'}
                onClick={() => view !== 'register' && switchView('register')}>Create account</button>
            </div>
          )}
          <h1 className="login-nb-title">{headingText}</h1>
          <p className="login-nb-sub">{subText}</p>

          <section className="login-nb-card" aria-label={headingText}>
            {setupNotice && (
              <p className="login-nb-success" role="status" style={{ marginBottom: 12 }}>
                {setupNotice}
              </p>
            )}
            {setupToken ? (
              <form key="setup" className="login-nb-form login-nb-view" onSubmit={submitSetup}>
                <div className="login-nb-field">
                  <label className="login-nb-label" htmlFor="nb-setup-password">
                    New staff password
                  </label>
                  <input
                    id="nb-setup-password"
                    className="login-nb-input"
                    type="password"
                    minLength={8}
                    placeholder="At least 8 characters"
                    value={setupPassword}
                    onChange={(e) => {
                      setError('');
                      setSetupPassword(e.target.value);
                    }}
                    required
                  />
                </div>
                <div className="login-nb-field">
                  <label className="login-nb-label" htmlFor="nb-setup-confirm">
                    Confirm password
                  </label>
                  <input
                    id="nb-setup-confirm"
                    className="login-nb-input"
                    type="password"
                    minLength={8}
                    placeholder="Re-enter password"
                    value={setupConfirm}
                    onChange={(e) => {
                      setError('');
                      setSetupConfirm(e.target.value);
                    }}
                    required
                  />
                </div>
                {error && (
                  <p className="login-nb-error" role="alert">
                    {error}
                  </p>
                )}
                <button type="submit" className="login-nb-primary" disabled={busy}>
                  {busy ? 'Saving…' : 'Set password →'}
                </button>
              </form>
            ) : (
              <>
            {view === 'phone' && (
              <form key="phone" className="login-nb-form login-nb-view" onSubmit={sendOtp} noValidate>
                <div className="login-nb-field">
                  <label className="login-nb-label" htmlFor="nb-phone">
                    Mobile number
                  </label>
                  <div className="login-nb-phone-group">
                    <span className="login-nb-prefix" aria-hidden="true">+91</span>
                    <input
                      id="nb-phone"
                      className="login-nb-phone-input"
                      type="tel"
                      inputMode="tel"
                      autoComplete="tel"
                      placeholder="98200 11223"
                      maxLength={20}
                      value={phone}
                      onChange={(e) => {
                        setError('');
                        setPhone(sanitizePhoneInput(e.target.value));
                      }}
                      onBlur={() => {
                        if (parsedPhone.valid) setPhone(parsedPhone.formatted);
                      }}
                    />
                  </div>
                </div>

                {error && (
                  <p className="login-nb-error" role="alert">
                    {error}
                  </p>
                )}

                <button
                  type="submit"
                  className="login-nb-primary"
                  disabled={!phoneValid || busy}
                >
                  {busy ? t('signin.sending') : 'Send OTP →'}
                </button>
              </form>
            )}

            {view === 'otp' && (
              <form
                key="otp"
                className="login-nb-form login-nb-view"
                onSubmit={(e) => {
                  e.preventDefault();
                  void verifyOtpCode();
                }}
              >
                <div className="login-nb-otp-header">
                  <p className="login-nb-otp-sent">
                    Code sent to <strong>+91 {digits.slice(0, 5)} {digits.slice(5)}</strong>
                  </p>
                  <button
                    type="button"
                    className="login-nb-inline-link"
                    onClick={() => switchView('phone')}
                  >
                    Change number
                  </button>
                </div>

                <div className="login-nb-field">
                  <span className="login-nb-label" id="nb-otp-group-label">
                    6-digit OTP
                  </span>
                  <div className="login-nb-otp-boxes" role="group" aria-labelledby="nb-otp-group-label">
                    {otpDigits.map((digit, index) => (
                      <input
                        key={index}
                        ref={(el) => {
                          otpRefs.current[index] = el;
                        }}
                        id={`nb-otp-${index}`}
                        className="login-nb-otp-box"
                        type="text"
                        inputMode="numeric"
                        pattern="[0-9]*"
                        autoComplete={index === 0 ? 'one-time-code' : 'off'}
                        aria-label={`Digit ${index + 1} of 6`}
                        maxLength={6}
                        value={digit}
                        onChange={(e) => handleOtpChange(index, e.target.value)}
                        onKeyDown={(e) => handleOtpKeyDown(index, e)}
                        onPaste={handleOtpPaste}
                      />
                    ))}
                  </div>
                </div>

                {testCode && (
                  <div className="login-nb-test-code">
                    <span>Test code: <strong>{testCode}</strong></span>
                    <button
                      type="button"
                      className="login-nb-inline-link"
                      style={{ minHeight: 32, padding: '2px 4px' }}
                      disabled={busy}
                      onClick={() => {
                        setOtpDigits(testCode.slice(0, 6).split(''));
                        void verifyOtpCode(testCode);
                      }}
                    >
                      Use code
                    </button>
                  </div>
                )}

                {error && (
                  <p className="login-nb-error" role="alert">
                    {error}
                  </p>
                )}

                <button
                  type="submit"
                  className="login-nb-primary"
                  disabled={otpCode.length !== 6 || busy}
                >
                  {busy ? t('signin.checking') : 'Verify'}
                </button>

                <div className="login-nb-otp-meta">
                  {resendIn > 0 ? (
                    <span>Resend in {formatCountdown(resendIn)}</span>
                  ) : (
                    <button
                      type="button"
                      className="login-nb-inline-link"
                      disabled={busy}
                      onClick={() => void sendOtp()}
                    >
                      Resend OTP
                    </button>
                  )}
                </div>
              </form>
            )}

            {isUserIdMode && (
              <div key="userid" className="login-nb-view">
                {!preview && <div className="login-nb-tabs" role="tablist" aria-label="Account sign in options">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={view === 'password'}
                    className="login-nb-tab"
                    onClick={() => switchView('password')}
                  >
                    Sign in
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={view === 'register'}
                    className="login-nb-tab"
                    onClick={() => switchView('register')}
                  >
                    Create account
                  </button>
                </div>}

                {view === 'password' ? (
                  <form className="login-nb-form" onSubmit={submitPassword}>
                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-login-id">
                        User ID or mobile number
                      </label>
                      <input
                        id="nb-login-id"
                        className="login-nb-input"
                        type="text"
                        autoCapitalize="none"
                        autoCorrect="off"
                        spellCheck={false}
                        autoComplete="username"
                        value={loginId}
                        onChange={(e) => setLoginId(e.target.value)}
                        required
                      />
                    </div>

                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-password">
                        Password
                      </label>
                      <div className="login-nb-pw-wrap">
                        <input
                          id="nb-password"
                          type={showPassword ? 'text' : 'password'}
                          autoComplete="current-password"
                          value={password}
                          onChange={(e) => setPassword(e.target.value)}
                          required
                        />
                        <button
                          type="button"
                          className="login-nb-pw-toggle"
                          onClick={() => setShowPassword((v) => !v)}
                        >
                          {showPassword ? 'Hide' : 'Show'}
                        </button>
                      </div>
                    </div>

                    {error && (
                      <p className="login-nb-error" role="alert">
                        {error}
                      </p>
                    )}

                    <button
                      type="submit"
                      className="login-nb-primary"
                      disabled={!loginId.trim() || !password || busy}
                    >
                      {busy ? t('signin.signingIn') : 'Sign in →'}
                    </button>

                    <button
                      type="button"
                      className="login-nb-inline-link"
                      onClick={() => switchView('phone')}
                    >
                      Use mobile OTP instead
                    </button>
                  </form>
                ) : (
                  <form className="login-nb-form" onSubmit={submitRegister} noValidate>
                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-reg-name">
                        Your name
                      </label>
                      <input
                        id="nb-reg-name"
                        className="login-nb-input"
                        type="text"
                        autoComplete="name"
                        autoCapitalize="words"
                        maxLength={80}
                        value={fullName}
                        onChange={(e) => setFullName(e.target.value)}
                      />
                    </div>

                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-reg-phone">
                        Mobile number
                      </label>
                      <div className="login-nb-phone-group">
                        <span className="login-nb-prefix" aria-hidden="true">+91</span>
                        <input
                          id="nb-reg-phone"
                          className="login-nb-phone-input"
                          type="tel"
                          inputMode="tel"
                          autoComplete="tel"
                          placeholder="98200 11223"
                          maxLength={20}
                          value={phone}
                          onChange={(e) => setPhone(sanitizePhoneInput(e.target.value))}
                          onBlur={() => {
                            if (parsedPhone.valid) setPhone(parsedPhone.formatted);
                          }}
                        />
                      </div>
                    </div>

                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-reg-userid">
                        Choose a user ID
                      </label>
                      <input
                        id="nb-reg-userid"
                        className="login-nb-input"
                        type="text"
                        autoCapitalize="none"
                        autoCorrect="off"
                        spellCheck={false}
                        autoComplete="username"
                        maxLength={30}
                        placeholder="e.g. ravi.patel"
                        aria-describedby="nb-userid-hint"
                        value={userId}
                        onChange={(e) => setUserId(e.target.value.toLowerCase().replace(/[^a-z0-9._]/g, ''))}
                      />
                      <p className="login-nb-hint" id="nb-userid-hint">
                        4 to 30 characters: lowercase letters, numbers, dot or underscore.
                      </p>
                    </div>

                    <div className="login-nb-field">
                      <label className="login-nb-label" htmlFor="nb-reg-password">
                        Choose a password
                      </label>
                      <div className="login-nb-pw-wrap">
                        <input
                          id="nb-reg-password"
                          type={showPassword ? 'text' : 'password'}
                          autoComplete="new-password"
                          aria-describedby="nb-pw-hint"
                          value={password}
                          onChange={(e) => setPassword(e.target.value)}
                        />
                        <button
                          type="button"
                          className="login-nb-pw-toggle"
                          onClick={() => setShowPassword((v) => !v)}
                        >
                          {showPassword ? 'Hide' : 'Show'}
                        </button>
                      </div>
                      <p className="login-nb-hint" id="nb-pw-hint">
                        At least 6 characters.
                      </p>
                    </div>

                    {error && (
                      <p className="login-nb-error" role="alert">
                        {error}
                      </p>
                    )}

                    {phoneTaken && (
                      <button
                        type="button"
                        className="login-nb-inline-link"
                        onClick={() => switchView('phone')}
                      >
                        Sign in with mobile OTP instead
                      </button>
                    )}

                    <button type="submit" className="login-nb-primary" disabled={busy}>
                      {busy ? t('signin.creating') : 'Create account →'}
                    </button>

                    <button
                      type="button"
                      className="login-nb-inline-link"
                      onClick={() => switchView('phone')}
                    >
                      Use mobile OTP instead
                    </button>
                  </form>
                )}
              </div>
            )}

            {view === 'staff' && (
              <form key="staff" className="login-nb-form login-nb-view" onSubmit={submitStaff}>
                <div className="login-nb-field">
                  <label className="login-nb-label" htmlFor="nb-staff-login">
                    Username or phone
                  </label>
                  <input
                    id="nb-staff-login"
                    className="login-nb-input"
                    type="text"
                    placeholder="e.g. shop1"
                    autoComplete="username"
                    value={staffLogin}
                    onChange={(e) => setStaffLogin(e.target.value)}
                    required
                  />
                </div>

                <div className="login-nb-field">
                  <label className="login-nb-label" htmlFor="nb-staff-password">
                    Password
                  </label>
                  <div className="login-nb-pw-wrap">
                    <input
                      id="nb-staff-password"
                      type={showStaffPassword ? 'text' : 'password'}
                      autoComplete="current-password"
                      value={staffPassword}
                      onChange={(e) => setStaffPassword(e.target.value)}
                      required
                    />
                    <button
                      type="button"
                      className="login-nb-pw-toggle"
                      onClick={() => setShowStaffPassword((v) => !v)}
                    >
                      {showStaffPassword ? 'Hide' : 'Show'}
                    </button>
                  </div>
                </div>

                {error && (
                  <p className="login-nb-error" role="alert">
                    {error}
                  </p>
                )}

                <button
                  type="submit"
                  className="login-nb-primary"
                  disabled={!staffLogin.trim() || !staffPassword.trim() || busy}
                >
                  {busy ? 'Please wait…' : 'Sign in →'}
                </button>

                <button
                  type="button"
                  className="login-nb-inline-link"
                  onClick={() => switchView('phone')}
                >
                  Back to mobile OTP
                </button>
              </form>
            )}
              </>
            )}
          </section>

          {(!preview || (!setupToken && (view === 'phone' || view === 'otp'))) && <>
          <div className="login-nb-divider" aria-hidden="true">
            <span>or</span>
          </div>

          <button
            type="button"
            className="login-nb-secondary-link"
            onClick={() => switchView(isUserIdMode ? 'phone' : 'password')}
          >
            {isUserIdMode ? 'Sign in with mobile OTP' : 'Sign in with user ID & password'}
          </button>

          </>}
          <footer className="login-nb-footer">
            <button
              type="button"
              className="login-nb-footer-link"
              onClick={() => switchView(view === 'staff' ? 'phone' : 'staff')}
            >
              {view === 'staff' ? 'Parent mobile login' : 'School or shop staff login'}
            </button>
            <span className="login-nb-footer-dot" aria-hidden="true">·</span>
            <Link className="login-nb-footer-link" to="/teacher/login">Teacher login</Link>
            <Link className="login-nb-footer-link" to="/school/login">School partner sign in</Link>
            {document.documentElement.dataset.mobile ?
              null :
              <Link className="login-nb-footer-link" to="/shop">Just browsing? View catalogue</Link>}
          </footer>
        </div>
      </main>
    </div>
  );
}
