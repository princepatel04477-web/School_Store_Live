import { createContext, useContext, useEffect, useState, ReactNode } from 'react';
import { ApiError, auth, User, logout, getStoredToken, setStoredTokens, clearStoredTokens } from './api';
import { purgeSavedData } from './store/persist';
import { storeState } from './store/storeState';

type C = {
  user: User | null;
  loading: boolean;
  /** Resolves with the signed-in user so callers can route by role. */
  acceptTeacher: (tokens: {access:string; refresh:string; user:User}) => Promise<User>;
  signIn: (u: string, p: string) => Promise<User>;
  signUp: (x: unknown) => Promise<User>;
  /** Parent sign-in with mobile number + OTP (creates the account on first use). */
  signInWithOtp: (phone: string, otp: string) => Promise<{ user: User; childrenLinked: number }>;
  signOut: () => void;
  /** Clears tokens and local user state without forcing a /login redirect. */
  clearSession: () => void;
};

const Context = createContext<C>({
  user: null,
  loading: true,
  acceptTeacher: async () => { throw new Error('not ready'); },
  signIn: async () => { throw new Error('not ready'); },
  signUp: async () => { throw new Error('not ready'); },
  signInWithOtp: async () => { throw new Error('not ready'); },
  signOut: () => {},
  clearSession: () => {},
});

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let mounted = true;
    getStoredToken('access').then((access) => {
      if (!mounted) return;
      if (access) {
        auth.me()
          .then((u) => {
            if (!mounted) return;
            setUser(u);
            storeState.mergeOnSignIn(u);
          })
          .catch((err: unknown) => {
            // Only clear tokens on explicit auth refusal; transient network/503 outages keep the session.
            if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
              logout();
            }
          })
          .finally(() => { if (mounted) setLoading(false); });
      } else {
        setLoading(false);
      }
    });
    return () => { mounted = false; };
  }, []);

  const save = async (tokens: { access: string; refresh: string; user?: User }) => {
    await setStoredTokens({ access: tokens.access, refresh: tokens.refresh });
    const signedIn = tokens.user ?? (await auth.me());
    setUser(signedIn);
    storeState.mergeOnSignIn(signedIn);
    return signedIn;
  };

  return (
    <Context.Provider
      value={{
        user,
        loading,
        acceptTeacher: save,
        signIn: async (u, p) => save(await auth.login(u, p)),
        signUp: async (x) => save(await auth.register(x)),
        signInWithOtp: async (phone, otp) => {
          const res = await auth.verifyOtp(phone, otp);
          const signedIn = await save(res);
          return { user: signedIn, childrenLinked: res.children_linked };
        },
        signOut: () => { logout(); },
        clearSession: () => {
          void clearStoredTokens();
          purgeSavedData();
          setUser(null);
        },
      }}
    >
      {children}
    </Context.Provider>
  );
}

export const useAuth = () => useContext(Context);
