/** Timings in milliseconds; ranges are `[min, max]` and a value inside is drawn per visit. */
export interface PetSchedule {
  /** Before the first visit once the home page is open. */
  firstVisit: [number, number];
  /** Between one visit's end and the next. */
  nextVisit: [number, number];
  /** How long the rabbit sits in the corner. */
  stay: [number, number];
  /** One hop in or out — the `.ragbits-pet` transform transition in `globals.css` is this long. */
  travel: number;
}

export const DEFAULT_PET_SCHEDULE: PetSchedule = {
  firstVisit: [2500, 6000],
  nextVisit: [30000, 90000],
  stay: [8000, 14000],
  travel: 2200,
};

/** Whether the user asked for less motion: the rabbits then sit still. */
export const reducedMotion = () =>
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;
