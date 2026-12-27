import { useCallback, useEffect, useRef, useState } from "react";
import { useBlocker } from "react-router-dom";
import { onLeaveRequest } from "@/services/leaveRequest";

/**
 * Holds navigation, project switches, sign-out and page reloads while a page
 * has unsaved edits. `pending` is true while the user has to choose.
 */
export function useUnsavedChanges() {
  // A ref, because an edit and a navigation can happen before the next render.
  const dirtyRef = useRef(false);
  const heldAction = useRef<(() => void) | null>(null);
  const [actionHeld, setActionHeld] = useState(false);
  const blocker = useBlocker(({ currentLocation, nextLocation }) => (
    dirtyRef.current && currentLocation.pathname !== nextLocation.pathname
  ));

  const setDirty = useCallback((dirty: boolean) => { dirtyRef.current = dirty; }, []);
  const isDirty = useCallback(() => dirtyRef.current, []);

  const guard = useCallback((action: () => void) => {
    if (!dirtyRef.current) { action(); return; }
    heldAction.current = action;
    setActionHeld(true);
  }, []);

  useEffect(() => onLeaveRequest((event) => {
    if (!dirtyRef.current) return;
    event.preventDefault();
    guard(event.detail);
  }), [guard]);

  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (dirtyRef.current) event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, []);

  const stay = () => {
    heldAction.current = null;
    setActionHeld(false);
    if (blocker.state === "blocked") blocker.reset();
  };
  const leave = () => {
    const action = heldAction.current;
    dirtyRef.current = false;
    heldAction.current = null;
    setActionHeld(false);
    if (blocker.state === "blocked") blocker.proceed();
    else action?.();
  };

  return { pending: actionHeld || blocker.state === "blocked", setDirty, isDirty, guard, stay, leave };
}
