import type { ReactNode } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';
import { useAuth } from '../auth';
import { IdOfficeWorkspace } from '../components/idcard/IdOfficeWorkspace';
import { ArrowLeft, Package, SchoolBuilding, SignOut } from '../components/ui/icons';
import '../components/teacher/teacher.css';

/*
 * Standalone Teachers & ID Office panel (/id-office).
 * ID_OFFICE staff see the office-only experience; BOSS also gets a clear return path to /boss.
 */

const NAV = [
  { to: '/id-office', label: 'Requests', icon: Package, end: true },
  { to: '/id-office/schools', label: 'Schools', icon: SchoolBuilding, end: false },
];

function OfficeShell({ children }: { children: ReactNode }) {
  const { user, signOut } = useAuth();
  const location = useLocation();
  const inRequest = location.pathname.startsWith('/id-office/request');
  const inSchool = location.pathname.startsWith('/id-office/school');
  const isBoss = user?.role === 'BOSS';

  return (
    <div className="tp-app">
      <header className="tp-top">
        <Link to="/id-office" className="tp-top-brand" aria-label="ID office home">
          <span className="brand-mark">S</span>
          <span className="tp-top-who">
            <b>{isBoss ? 'Teachers & ID Office' : 'ID Office'}</b>
            <small>{[user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username}</small>
          </span>
        </Link>
        <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
          {isBoss && (
            <Link to="/boss" className="tp-icon-btn">
              <ArrowLeft width={16} height={16} />
              <span>Boss Panel</span>
            </Link>
          )}
          <button type="button" className="tp-icon-btn" onClick={signOut}>
            <SignOut width={20} height={20} />
            <span>Sign out</span>
          </button>
        </div>
      </header>
      <main className="tp-main">{children}</main>
      <nav className="tp-nav io-nav" aria-label="ID office">
        {NAV.map(({ to, label, icon: Icon, end }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            className={({ isActive }) =>
              isActive || (to === '/id-office' && inRequest) || (to === '/id-office/schools' && inSchool)
                ? 'tp-nav-item is-active'
                : 'tp-nav-item'
            }
          >
            <Icon width={22} height={22} />
            <span>{label}</span>
          </NavLink>
        ))}
      </nav>
    </div>
  );
}

export default function IdOffice() {
  const { user } = useAuth();
  return (
    <OfficeShell>
      <IdOfficeWorkspace
        basePath="/id-office"
        mode={user?.role === 'BOSS' ? 'boss' : 'office'}
      />
    </OfficeShell>
  );
}
