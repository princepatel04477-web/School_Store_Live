// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import Login from './Login';
import * as apiModule from '../api';

const signIn = vi.fn();
const signUp = vi.fn();
const signInWithOtp = vi.fn();

let mockUser: apiModule.User | null = null;

vi.mock('../auth', () => ({
  useAuth: () => ({
    user: mockUser,
    loading: false,
    signIn,
    signUp,
    signInWithOtp,
    signOut: vi.fn(),
    clearSession: vi.fn(),
  }),
}));

function renderLogin() {
  return render(
    <MemoryRouter initialEntries={['/login']}>
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/account" element={<div>Account Destination</div>} />
        <Route path="/boss" element={<div>Boss Destination</div>} />
        <Route path="/shop" element={<div>Shop Destination</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('Login page neo-brutalist redesign', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    signIn.mockReset();
    signUp.mockReset();
    signInWithOtp.mockReset();
    mockUser = null;
  });

  afterEach(cleanup);

  it('sends OTP, supports 6-digit paste, verifies, and supports resend / change number', async () => {
    const sendOtp = vi.spyOn(apiModule.auth, 'sendOtp').mockResolvedValue({ detail: 'sent', expires_in_seconds: 300 });
    signInWithOtp.mockResolvedValue({ user: { id: 'p1', username: 'p1', role: 'PARENT', city: null }, childrenLinked: 0 });

    renderLogin();
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '+91 98200 11223' } });
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));

    await waitFor(() => expect(sendOtp).toHaveBeenCalledWith('9820011223'));
    expect(screen.getByText(/Resend in 0:30/)).toBeDefined();

    // Paste 6-digit OTP into first box
    const box1 = screen.getByLabelText('Digit 1 of 6');
    fireEvent.paste(box1, { clipboardData: { getData: () => '482910' } });

    expect((screen.getByLabelText('Digit 1 of 6') as HTMLInputElement).value).toBe('4');
    expect((screen.getByLabelText('Digit 6 of 6') as HTMLInputElement).value).toBe('0');

    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await waitFor(() => expect(signInWithOtp).toHaveBeenCalledWith('9820011223', '482910'));
    expect(await screen.findByText('Account Destination')).toBeDefined();
  });

  it('supports change number from OTP view', async () => {
    vi.spyOn(apiModule.auth, 'sendOtp').mockResolvedValue({ detail: 'sent', expires_in_seconds: 300 });
    renderLogin();

    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '9820011223' } });
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));

    await screen.findByLabelText('Digit 1 of 6');
    fireEvent.click(screen.getByRole('button', { name: 'Change number' }));
    expect(screen.getByLabelText('Mobile number')).toBeDefined();
  });

  it('supports user ID & password sign in inside the same card', async () => {
    signIn.mockResolvedValue({ id: 'p2', username: 'ravi.patel', role: 'PARENT', city: null });
    renderLogin();

    fireEvent.click(screen.getByRole('button', { name: 'Sign in with user ID & password' }));
    fireEvent.change(screen.getByLabelText('User ID or mobile number'), { target: { value: 'ravi.patel' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'secret12' } });
    fireEvent.click(screen.getByRole('button', { name: /Sign in →/i }));

    await waitFor(() => expect(signIn).toHaveBeenCalledWith('ravi.patel', 'secret12'));
    expect(await screen.findByText('Account Destination')).toBeDefined();
  });

  it('supports creating a parent account inside the same card', async () => {
    signUp.mockResolvedValue({ id: 'p3', username: 'diya.shah', role: 'PARENT', city: null });
    renderLogin();

    fireEvent.click(screen.getByRole('button', { name: 'Sign in with user ID & password' }));
    fireEvent.click(screen.getByRole('tab', { name: 'Create account' }));

    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Diya Shah' } });
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '9820011223' } });
    fireEvent.change(screen.getByLabelText('Choose a user ID'), { target: { value: 'diya.shah' } });
    fireEvent.change(screen.getByLabelText('Choose a password'), { target: { value: 'secret12' } });
    fireEvent.click(screen.getByRole('button', { name: /Create account →/i }));

    await waitFor(() =>
      expect(signUp).toHaveBeenCalledWith({
        phone: '9820011223',
        username: 'diya.shah',
        password: 'secret12',
        first_name: 'Diya',
        last_name: 'Shah',
      }),
    );
    expect(await screen.findByText('Account Destination')).toBeDefined();
  });

  it('supports staff sign in and catalogue navigation', async () => {
    signIn.mockResolvedValue({ id: 'b1', username: 'boss', role: 'BOSS', city: null });
    renderLogin();

    const catLink = screen.getByRole('link', { name: /View catalogue/i });
    expect(catLink.getAttribute('href')).toBe('/shop');

    fireEvent.click(screen.getByRole('button', { name: 'School or shop staff login' }));
    fireEvent.change(screen.getByLabelText('Username or phone'), { target: { value: 'boss' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'boss1234' } });
    fireEvent.click(screen.getByRole('button', { name: /Sign in →/i }));

    await waitFor(() => expect(signIn).toHaveBeenCalledWith('boss', 'boss1234'));
    expect(await screen.findByText('Boss Destination')).toBeDefined();
  });

  it('shows slim signed-in bar with Continue and Sign out when a session exists', () => {
    mockUser = { id: 'b1', username: 'boss', first_name: 'Boss', last_name: 'User', role: 'BOSS', city: null };
    const logoutSpy = vi.spyOn(apiModule, 'logout').mockImplementation(() => {});

    renderLogin();
    expect(screen.getByText(/Signed in as/)).toBeDefined();
    expect(screen.getByText('Boss User')).toBeDefined();
    expect(screen.getByText(/\(Owner\)/)).toBeDefined();

    fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
    expect(logoutSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: /Continue/i }));
    expect(screen.getByText('Boss Destination')).toBeDefined();
  });
});
