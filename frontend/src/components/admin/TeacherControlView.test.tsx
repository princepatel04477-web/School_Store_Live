// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TeacherControlView } from './TeacherControlView';
import { portalApi, teacherAdmin } from '../../api';

vi.mock('../../auth', () => ({
  useAuth: () => ({ user: { id: 'boss-1', role: 'BOSS', username: 'boss' } }),
}));

describe('TeacherControlView security & reset workflow', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(portalApi, 'cities').mockResolvedValue({ count: 0, results: [] } as never);
    vi.spyOn(portalApi, 'schools').mockResolvedValue({ count: 0, results: [] } as never);
    vi.spyOn(teacherAdmin, 'list').mockResolvedValue({
      count: 1,
      results: [
        {
          id: 't1',
          username: '123456',
          role: 'TEACHER',
          first_name: 'Ramesh',
          last_name: 'Sharma',
          school_name: 'DPS Surat',
          is_active: true,
        },
      ],
    });
  });

  afterEach(cleanup);

  it('never renders a password-reveal toggle or exposes stored passwords in the table', async () => {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <TeacherControlView />
      </QueryClientProvider>,
    );

    expect(await screen.findByText('Ramesh Sharma')).toBeDefined();
    expect(screen.queryByText('998877')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Show' })).toBeNull();
    expect(screen.getByText(/Protected \(reset to issue a one-time password\)/)).toBeDefined();
  });

  it('shows a one-time dismissible notice with a setup link when resetting a password', async () => {
    vi.spyOn(teacherAdmin, 'regeneratePassword').mockResolvedValue({
      id: 't1',
      username: '123456',
      reset_token: 'tok-reset-445566',
      expires_at: '2026-12-18T16:00:00Z',
    });

    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <TeacherControlView />
      </QueryClientProvider>,
    );

    const resetBtn = await screen.findByRole('button', { name: 'Reset password' });
    fireEvent.click(resetBtn);

    await waitFor(() => {
      expect(screen.getByText(/tok-reset-445566/)).toBeDefined();
    });
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/tok-reset-445566/)).toBeNull();
  });
});
