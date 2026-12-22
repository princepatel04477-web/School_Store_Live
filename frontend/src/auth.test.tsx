// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { AuthProvider, useAuth } from './auth';
import * as apiModule from './api';

function Probe() {
  const { user, loading, clearSession } = useAuth();
  if (loading) return <div>loading</div>;
  return (
    <div>
      <span>{user ? user.username : 'guest'}</span>
      <button type="button" onClick={clearSession}>
        Clear
      </button>
    </div>
  );
}

describe('AuthProvider resilience', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it('keeps stored tokens when /auth/me fails with a 503 outage', async () => {
    vi.spyOn(apiModule, 'getStoredToken').mockResolvedValue('valid-access');
    vi.spyOn(apiModule.auth, 'me').mockRejectedValue(new apiModule.ApiError('Server offline', 503));
    const logoutSpy = vi.spyOn(apiModule, 'logout').mockImplementation(() => {});

    render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );

    await waitFor(() => expect(screen.getByText('guest')).toBeDefined());
    expect(logoutSpy).not.toHaveBeenCalled();
  });

  it('logs out when /auth/me rejects with 401', async () => {
    vi.spyOn(apiModule, 'getStoredToken').mockResolvedValue('expired-access');
    vi.spyOn(apiModule.auth, 'me').mockRejectedValue(new apiModule.ApiError('Unauthorized', 401));
    const logoutSpy = vi.spyOn(apiModule, 'logout').mockImplementation(() => {});

    render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );

    await waitFor(() => expect(logoutSpy).toHaveBeenCalledTimes(1));
  });
});
