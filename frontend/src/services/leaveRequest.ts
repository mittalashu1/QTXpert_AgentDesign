const LEAVE_EVENT = "qtxpert-leave-request";

/**
 * Runs an action that discards the open page, such as switching project or
 * signing out. A page with unsaved edits can hold the action and run it later.
 */
export function requestLeave(action: () => void) {
  const event = new CustomEvent(LEAVE_EVENT, { cancelable: true, detail: action });
  if (window.dispatchEvent(event)) action();
}

export function onLeaveRequest(handler: (event: CustomEvent<() => void>) => void) {
  const listener = (event: Event) => handler(event as CustomEvent<() => void>);
  window.addEventListener(LEAVE_EVENT, listener);
  return () => window.removeEventListener(LEAVE_EVENT, listener);
}
