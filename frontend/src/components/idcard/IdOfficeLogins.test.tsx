// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { IdOfficeWorkspace } from './IdOfficeWorkspace';

vi.mock('../../auth', () => ({
  useAuth: () => ({ user: { id: 'io', username: 'office', role: 'ID_OFFICE' }, loading: false, signOut: vi.fn() }),
}));

const calls: string[] = [];
const teacher = (over: object) => ({ role: 'TEACHER', is_active: true, office_can_change: true, password_set: true, ...over });
const rows = [
  teacher({ id: 't1', username: '111111', first_name: 'Ritu' }),
  teacher({ id: 't2', username: '222222', first_name: 'Asha', password_set: false }),
  teacher({ id: 't3', username: '333333', first_name: 'Mina', is_active: false }),
  teacher({ id: 't4', username: '444444', first_name: 'Roam', office_can_change: false, all_schools_access: true }),
];

function answer(url: string, method: string) {
  const link = { setup_token: 'tok/1', setup_expires_at: '2026-12-23T10:00:00Z' };
  if (method === 'POST' && url.endsWith('/setup-link/')) return { ...rows.find((r) => url.includes(r.id)), ...link };
  if (method === 'POST') return { ...teacher({ id: 'new', username: '555555', first_name: 'Meena' }), ...link };
  if (url.includes('/id-office/teachers/')) return { results: rows };
  if (/\/id-office\/schools\/[^?/]+\//.test(url)) return { id: 'sch', name: 'Alpha School', code: 'A', city_name: 'Surat', branches: [] };
  return { results: [], next: null };
}

async function openLogins() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/id-office/school/sch']}>
        <Routes>
          <Route path="/id-office/*" element={<IdOfficeWorkspace basePath="/id-office" mode="office" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText('ID card logins'));
  await screen.findByText('Ritu');
}

describe('ID card logins', () => {
  beforeEach(() => {
    calls.length = 0;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input instanceof Request ? input.url : input);
      const method = init?.method || 'GET';
      if (method !== 'GET') calls.push(`${method} ${url.replace(/^.*\/api/, '')}`);
      return new Response(JSON.stringify(answer(url, method)), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('gives a one-time link for a new login and copies it with the user ID', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    await openLogins();
    fireEvent.click(screen.getByRole('button', { name: '+ New teacher login' }));
    fireEvent.change(screen.getByLabelText('First name'), { target: { value: 'Meena' } });
    fireEvent.click(screen.getByRole('button', { name: 'Make login' }));

    expect(await screen.findByText('Login made for Meena')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Copy message' }));
    await screen.findByRole('button', { name: 'Copied' });
    const message = writeText.mock.calls[0][0];
    expect(message).toContain('555555');
    expect(message).toContain('/login?setup_token=tok%2F1');
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(screen.queryByText(/setup_token/)).toBeNull();
  });

  it('asks first when a working password would stop, and not when none was chosen', async () => {
    await openLogins();
    expect(screen.getAllByText('Can sign in')).toHaveLength(2);
    expect(screen.getAllByText('Waiting for setup')).toHaveLength(1);
    const buttons = screen.getAllByRole('button', { name: 'New setup link' });
    expect(buttons).toHaveLength(2); // not for the paused or the every-school login
    fireEvent.click(buttons[0]);
    expect(calls).toEqual([]);
    fireEvent.click(await screen.findByRole('button', { name: 'Make link' }));
    expect(await screen.findByText('New setup link for Ritu')).toBeTruthy();
    fireEvent.click(screen.getAllByRole('button', { name: 'New setup link' })[1]);
    expect(await screen.findByText('New setup link for Asha')).toBeTruthy();
    await waitFor(() => expect(calls).toEqual(['POST /id-office/teachers/t1/setup-link/', 'POST /id-office/teachers/t2/setup-link/']));
  });
});
