/** Integration boundary: Arena 9 must supply exact routes and response contracts.
 * No calls or fabricated workflow results are made until that handoff is reviewed. */
export const workflowAvailability = { available: false, reason: 'Awaiting the Arena 9 backend API handoff.' } as const;
