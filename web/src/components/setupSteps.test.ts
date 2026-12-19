import { describe, expect, it } from 'vitest';
import { blockingSteps, firstIncompleteStep, type SetupFacts } from './setupSteps';

const FRESH: SetupFacts = {
  githubOk: false, providerOffered: false, scopedModelCount: 0, rolesAssigned: 0, projectCount: 0,
};
const ALL_REQUIRED: SetupFacts = {
  githubOk: true, providerOffered: true, scopedModelCount: 3, rolesAssigned: 5, projectCount: 0,
};

describe('setup wizard resume point', () => {
  it('a fresh install starts at GitHub', () => {
    expect(firstIncompleteStep(FRESH)).toBe('github');
  });

  it('GitHub connected but no provider resumes at the providers step', () => {
    expect(firstIncompleteStep({ ...FRESH, githubOk: true })).toBe('providers');
  });

  it('a provider without a catalog model resumes at models, and missing roles at agents', () => {
    expect(firstIncompleteStep({ ...FRESH, githubOk: true, providerOffered: true })).toBe('models');
    expect(firstIncompleteStep({ ...ALL_REQUIRED, rolesAssigned: 4 })).toBe('agents');
  });

  it('every required step done but no project resumes at the first project', () => {
    expect(firstIncompleteStep(ALL_REQUIRED)).toBe('project');
    expect(blockingSteps(ALL_REQUIRED)).toEqual([]);
  });

  it('a project present means the wizard is finished', () => {
    expect(firstIncompleteStep({ ...ALL_REQUIRED, projectCount: 1 })).toBe('finish');
  });

  it('a migrated install with projects is complete: no step blocks it, even when a required check reads as missing', () => {
    const migrated: SetupFacts = { ...FRESH, githubOk: true, providerOffered: true, scopedModelCount: 1,
      rolesAssigned: 5, projectCount: 2 };
    expect(firstIncompleteStep(migrated)).toBe('finish');
    expect(blockingSteps(migrated)).toEqual([]);
  });

  it('lists every blocking required step in wizard order while the project step is blocked', () => {
    expect(blockingSteps(FRESH)).toEqual(['github', 'providers', 'models', 'agents']);
  });
});
