/**
 * The setup wizard's steps, derived from server state only (no stored progress). Required steps must all be done
 * before the first project can be added; MCP is optional and never blocks; Finish is the readiness summary.
 */
export const SETUP_STEPS = ['github', 'providers', 'models', 'agents', 'mcp', 'project', 'finish'] as const;
export type SetupStep = (typeof SETUP_STEPS)[number];

/** Facts the wizard reads from the existing queries. Each one is the same check the step's own page makes. */
export type SetupFacts = {
  /** useGithub().data.ok */
  githubOk: boolean;
  /** At least one offered provider (isOfferedProvider). */
  providerOffered: boolean;
  /** scopedModels(...).length > 0 */
  scopedModelCount: number;
  /** Roles from useRoles() that have a model, out of the five. */
  rolesAssigned: number;
  /** useProjects().data.projects.length */
  projectCount: number;
};

export const REQUIRED_ROLE_COUNT = 5;

/** Whether one step is done. MCP is never required, so it is never "incomplete". */
export function isStepDone(step: SetupStep, facts: SetupFacts): boolean {
  switch (step) {
    case 'github':
      return facts.githubOk;
    case 'providers':
      return facts.providerOffered;
    case 'models':
      return facts.scopedModelCount > 0;
    case 'agents':
      return facts.rolesAssigned >= REQUIRED_ROLE_COUNT;
    case 'mcp':
      return true;
    case 'project':
      return facts.projectCount > 0;
    case 'finish':
      return facts.projectCount > 0;
  }
}

/**
 * A configured project means the install was set up before (a migrated install): its required configuration is
 * reused as it is, so no step is reported as blocking and the wizard never forces a first-run path on it.
 */
export function blockingSteps(facts: SetupFacts): SetupStep[] {
  if (facts.projectCount > 0) {
    return [];
  }
  return (['github', 'providers', 'models', 'agents'] as SetupStep[]).filter((step) => !isStepDone(step, facts));
}

/** The first required step that is not done, or 'finish' when every required step is done (resume point). */
export function firstIncompleteStep(facts: SetupFacts): SetupStep {
  const required: SetupStep[] = ['github', 'providers', 'models', 'agents', 'project'];
  if (facts.projectCount > 0) {
    return 'finish';
  }
  return required.find((step) => !isStepDone(step, facts)) ?? 'finish';
}
