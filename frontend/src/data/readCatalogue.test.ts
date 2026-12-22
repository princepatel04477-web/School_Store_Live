import { afterEach, expect, it, vi } from 'vitest';
import { api } from '../api';
import { readCatalogue } from './readCatalogue';

vi.mock('../api', () => ({ api: vi.fn() }));
afterEach(() => { vi.useRealTimers(); vi.resetAllMocks(); });

it('aborts a stalled catalogue request and lets the caller retry', async () => {
  vi.useFakeTimers();
  vi.mocked(api).mockImplementationOnce((_path, init) => new Promise((_, reject) => {
    init!.signal!.addEventListener('abort', () => reject(new Error('aborted')));
  }));
  const result = expect(readCatalogue('/public/products/')).rejects.toThrow('too long');
  await vi.advanceTimersByTimeAsync(15000);
  await result;
  expect(api).toHaveBeenCalledTimes(1);
});

it('clears the deadline after a successful response', async () => {
  vi.useFakeTimers();
  vi.mocked(api).mockResolvedValueOnce([]);
  expect(await readCatalogue('/public/schools/')).toEqual([]);
  expect(vi.getTimerCount()).toBe(0);
});
