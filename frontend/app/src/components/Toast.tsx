import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from 'react';
import { Icon } from './Icon';

interface ToastItem { id: number; text: string }

const ToastContext = createContext<(text: string) => void>(() => {});

const TOAST_MS = 6000;

// Action receipts («Погоджено», «Записано») announced politely to screen readers.
export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const next = useRef(1);

  const dismiss = useCallback((id: number) => setItems(list => list.filter(item => item.id !== id)), []);
  const show = useCallback((text: string) => {
    const id = next.current++;
    setItems(list => [...list.slice(-2), { id, text }]);
    window.setTimeout(() => dismiss(id), TOAST_MS);
  }, [dismiss]);

  return (
    <ToastContext.Provider value={show}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {items.map(item => (
          <div key={item.id} className="toast">
            <span>{item.text}</span>
            <button type="button" aria-label="Закрити повідомлення" onClick={() => dismiss(item.id)}>
              <Icon name="close" />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): (text: string) => void {
  return useContext(ToastContext);
}
