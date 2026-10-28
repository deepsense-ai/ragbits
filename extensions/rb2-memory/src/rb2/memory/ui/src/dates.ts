const THIS_YEAR: Intl.DateTimeFormatOptions = { month: 'short', day: 'numeric' }
const OTHER_YEAR: Intl.DateTimeFormatOptions = { month: 'short', day: 'numeric', year: 'numeric' }

/** A date the way the panel shows it: "Oct 21", with the year when it is another year's. */
export function shortDate(iso: string): string {
    const date = new Date(iso)
    return date.toLocaleDateString(undefined, date.getFullYear() === new Date().getFullYear() ? THIS_YEAR : OTHER_YEAR)
}
