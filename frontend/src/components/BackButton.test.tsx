// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { BackButton, hasStoreHistory, useBackHandler } from './BackButton';
import { setLang } from '../i18n';

const mockNavigate = vi.fn();

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

function renderBackButton(withHandler?: { handler: () => void; enabled: boolean }) {
  function Host() {
    useBackHandler(withHandler?.handler ?? (() => {}), Boolean(withHandler?.enabled));
    return <BackButton />;
  }

  return render(
    <MemoryRouter>
      <Host />
    </MemoryRouter>
  );
}

describe('BackButton', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setLang('en');
    window.history.replaceState({ idx: 0 }, '');
  });

  afterEach(() => {
    cleanup();
  });

  it('hasStoreHistory returns true only when router idx > 0', () => {
    window.history.replaceState(null, '');
    expect(hasStoreHistory()).toBe(false);

    window.history.replaceState({ idx: 0 }, '');
    expect(hasStoreHistory()).toBe(false);

    window.history.replaceState({ idx: 1 }, '');
    expect(hasStoreHistory()).toBe(true);
  });

  it('runs the active in-page back handler before navigating', () => {
    const handler = vi.fn();
    window.history.replaceState({ idx: 2 }, '');
    renderBackButton({ handler, enabled: true });

    fireEvent.click(screen.getByRole('button', { name: /go back/i }));

    expect(handler).toHaveBeenCalledTimes(1);
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('goes back in store history when idx > 0 and no handler handles it', () => {
    window.history.replaceState({ idx: 2 }, '');
    renderBackButton();

    fireEvent.click(screen.getByRole('button', { name: /go back/i }));

    expect(mockNavigate).toHaveBeenCalledWith(-1);
  });

  it('goes to home page when there is no store history', () => {
    window.history.replaceState({ idx: 0 }, '');
    renderBackButton();

    fireEvent.click(screen.getByRole('button', { name: /go back/i }));

    expect(mockNavigate).toHaveBeenCalledWith('/');
  });
});
