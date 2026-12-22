import { api } from '../api';

// Bound each page separately. React Query already retries a failed read once.
export async function readCatalogue<T>(path: string): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15_000);
  try {
    return await api<T>(path, { signal: controller.signal });
  } catch (error) {
    if (controller.signal.aborted) {
      throw new Error('The catalogue took too long to load. Please try again.');
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
