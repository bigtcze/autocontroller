#!/usr/bin/env python3
"""Interactive, resumable GitHub onboarding. All runtime state stays outside checkouts."""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import fcntl
from urllib.parse import quote

import bootstrap_policy
import controller_standard
from bootstrap_policy import VERSION
import release_policy as releases
import lifecycle
import agent_roles
import storage

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT/'config.json'
SPEC = importlib.util.spec_from_file_location('controller', ROOT/'autonomy-controller.py')
c = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(c)


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True)


def gh(*args):
    return c.gh_json(*args)


def repo_url(value):
    # One rule for CLI and web (S9): management.repo_url_parts owns the regex and the `.`/`..` refusal.
    import management
    try:
        return management.repo_url_parts(value)
    except management.ManagementError as exc:
        raise ValueError('Enter a GitHub repository URL, e.g. https://github.com/owner/repository') from exc


def identifier(repo):
    return re.sub(r'[^a-z0-9_-]', '-',repo.split('/')[1].lower())[:42].strip('-_')[:42] or 'repository'


def repo_key(repo):
    return identifier(repo)+'-'+hashlib.sha256(repo.lower().encode()).hexdigest()[:12]


def opencode_binary():
    """The managed runtime launcher beside this checkout's controller (never the system or personal OpenCode)."""
    launcher = ROOT/'managed_runtime.py'
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise ValueError(f'Managed runtime launcher is missing or not executable: {launcher}')
    return str(launcher)


RUNTIME_HINT = ('Start the managed runtime with `systemctl --user start autocontroller-runtime.service` '
                'and configure providers in state/runtime/config/opencode.json; set native role models '
                'with `autocontroller roles set ROLE MODEL`.')


PINNED_OPENCODE_VERSION = json.loads((ROOT/'runtime.lock.json').read_text(encoding='utf-8'))['components']['opencode']['version']


LAUNCHER_NO_SERVER_RC = 69  # managed_runtime.EXIT_UNAVAILABLE: no live managed server yet
RUNTIME_READY_SECONDS = 30.0
RUNTIME_READY_INTERVAL = 1.0


def _api_get(binary, path):
    """One read-only `api GET` through the managed launcher; the parsed `data`, or None on a 404."""
    try:
        doc=json.loads(c.command([sys.executable,binary,'api','GET',path],timeout=30))
    except c.ControllerError as exc:
        if '404' in str(exc): return None
        if f'rc={LAUNCHER_NO_SERVER_RC}:' in str(exc): raise RuntimeNotReady(f'The managed OpenCode runtime is not running. {RUNTIME_HINT}') from exc
        raise ValueError(f'The managed OpenCode runtime is not running or not reachable. {RUNTIME_HINT}') from exc
    except ValueError as exc:
        raise ValueError(f'The managed OpenCode runtime returned an invalid response for {path}. {RUNTIME_HINT}') from exc
    return doc.get('data',doc) if isinstance(doc,dict) else None


class RuntimeNotReady(ValueError):
    """The launcher reported no live managed server (exit 69). The only retryable preflight failure."""


def wait_for_runtime(binary, *, seconds=RUNTIME_READY_SECONDS, interval=RUNTIME_READY_INTERVAL,
                     sleep=None, clock=None):
    """Poll `api GET /api/info` until the managed server answers, for at most `seconds`.

    Only RuntimeNotReady (launcher exit 69) retries. Any other failure is raised at once. Returns the
    parsed /api/info data. Raises ValueError with the hint when the bound passes.
    """
    import time
    sleep=sleep or time.sleep; clock=clock or time.monotonic
    deadline=clock()+seconds
    while True:
        try:
            return _api_get(binary,'/api/info')
        except RuntimeNotReady as exc:
            if clock()>=deadline:
                raise ValueError(f'The managed OpenCode runtime did not answer within {seconds:g}s. {RUNTIME_HINT}') from exc
        sleep(interval)


def ensure_runtime(binary):
    """Probe `/api/info` once. Start autocontroller-runtime.service and wait only when no server answers (exit 69).

    Returns the parsed /api/info data. A server that is already running is never restarted or re-enabled.
    """
    try:
        return _api_get(binary,'/api/info')
    except RuntimeNotReady:
        run('systemctl','--user','enable','--now','autocontroller-runtime.service')
        return wait_for_runtime(binary)


def reload_stale_roles(binary):
    """Restart an idle managed runtime that serves role rows older than the database (#126 N1), before any preflight.

    The runtime reads the five native roles only when it starts, and the wizard's or CLI's role writes do not reload
    it. Onboarding's preflight then finds the served agents mismatched and fails after the clone. So, only while no
    controller runs (the same test as apply's, so a live controller is never restarted here), a live server whose
    recorded roles_sha256 differs from the current rows is restarted once, and this waits for it to answer. A live
    server that is current, or no live server (ensure_runtime starts one), is left alone. A failed restart raises
    ValueError before any repository mutation. Returns True when it restarted the runtime, so the caller re-probes.
    """
    import management
    if lifecycle.controller_running(ROOT) or lifecycle.controller_lock_held(ROOT):
        return False  # the controller is live: onboarding's preflight keeps its refusal and hint
    record = management._runtime_record(ROOT)
    if record is None:
        return False  # no live server: ensure_runtime starts one with the current rows
    current = management.roles_digest(ROOT)
    served = record.get('roles_sha256')
    if current is None or not isinstance(served, str) or served == current:
        return False
    if lifecycle.systemctl('restart', unit=lifecycle.RUNTIME_UNIT) != 0:
        raise ValueError('Restarting the managed OpenCode runtime to load the new roles failed; no repository was changed. '
                         'Inspect autocontroller-runtime.service and retry.')
    print('Restarted the managed OpenCode runtime to load the controller roles.')
    wait_for_runtime(binary)
    return True


def runtime_preflight(binary, directory=None, *, info=None):
    """Read-only check of the running managed OpenCode: pinned version and the five agent roles. No model request.

    The version check needs no directory, so onboarding runs it before any checkout exists; `info` is the
    /api/info data from ensure_runtime (probed here when omitted). The per-location role check needs
    `directory` and runs only when one is given.
    """
    import urllib.parse
    if info is None: info=_api_get(binary,'/api/info')
    if not isinstance(info,dict) or info.get('version')!=PINNED_OPENCODE_VERSION:
        raise ValueError(f'The managed OpenCode runtime must report the pinned version {PINNED_OPENCODE_VERSION}. {RUNTIME_HINT}')
    if directory is None:
        print('Managed OpenCode runtime is reachable and reports the pinned version.')
        return
    # The five live definitions at the project location must match the database-derived ones. Any mismatch,
    # missing role or unreachable server fails closed; nothing is started and no model is called.
    query='?location[directory]='+urllib.parse.quote(str(directory),safe='')
    import managed_runtime
    try:
        _raw, managed = managed_runtime.read_managed_config(ROOT)
    except managed_runtime.ManagedRuntimeError as exc:
        # An unreadable managed config is reported as one line, like the other onboarding refusals (no traceback).
        raise ValueError(f'The managed OpenCode config cannot be read: {exc}. {RUNTIME_HINT}') from exc
    default_model = managed.get('model') if isinstance(managed.get('model'), str) else None
    expected=agent_roles.expected_roles(storage.read_role_models(ROOT/'state'/storage.DB_NAME), default_model)
    problems=agent_roles.verify_agents(lambda path: _api_get(binary,path), query, expected)
    if problems:
        raise ValueError('OpenCode agent roles do not match the controller roles: '+'; '.join(problems[:5])+'. '+RUNTIME_HINT)
    print('Managed OpenCode runtime is reachable; the five agent roles match the controller roles.')


def authorize():
    if os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'):
        raise ValueError('Unset temporary GH_TOKEN/GITHUB_TOKEN; onboarding needs persistent gh login for the background service.')
    rc, _, _ = c.gh_call(['gh','auth','status','--hostname','github.com'],timeout=30)
    if rc:
        # Login and scope refresh keep the terminal for interactive authorization.
        run('gh','auth','login','--hostname','github.com','--git-protocol','https','--web','--scopes','project,workflow')
    # Scope header contains only scope names. Never read/print the token.
    headers=c.command(['gh','api','-i','user'],timeout=30)
    import management
    if not management.GITHUB_REQUIRED_SCOPES.issubset(management.github_scopes(headers)):
        run('gh','auth','refresh','--hostname','github.com','--scopes','repo,project,workflow')
    c.command(['gh','auth','setup-git','--hostname','github.com'],timeout=30)
    identity=gh('api','user')
    if not identity.get('login') or not identity.get('id'): raise ValueError('Could not resolve GitHub account')
    return identity


def repo_details(repo):
    info=gh('api',f'repos/{repo}')
    permissions=info.get('permissions') or {}
    if info.get('archived') or info.get('disabled') or not permissions.get('push'):
        raise ValueError('Repository is archived, disabled, or lacks write access.')
    if not info.get('has_issues'):
        if not permissions.get('admin'): raise ValueError('Issues are disabled and this account cannot enable them.')
        info=gh('api','--method','PATCH',f'repos/{repo}','-F','has_issues=true')
    canonical=info['full_name']; branch=info.get('default_branch') or 'main'
    if not branch or branch.startswith('-'): raise ValueError('Invalid default branch')
    method=next((method for method, field in (('squash','allow_squash_merge'),('merge','allow_merge_commit'),('rebase','allow_rebase_merge')) if info.get(field)),None)
    if not method: raise ValueError('Repository has no supported merge method.')
    return info,canonical,branch,method


def create_checkout(repo, branch, directory, user):
    directory.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    expected=f'https://github.com/{repo}.git'
    if directory.exists():
        if not (directory/'.git').is_dir() or directory.is_symlink(): raise ValueError('Existing checkout path is not a managed Git repository')
        # Read the stored origin, not `remote get-url`: a global insteadOf rewrite
        # (mirror/proxy) would make get-url return the rewritten address and refuse
        # a checkout that onboarding itself cloned.
        # Exactly one origin: `--get` would silently take the last of several values.
        origins=[v.strip() for v in c.command(['git','-C',str(directory),'config','--get-all','remote.origin.url']).splitlines() if v.strip()]
        if len(origins)!=1: raise ValueError('Checkout must have exactly one origin URL; refusing ambiguous origin')
        if repo_url(origins[0]).lower()!=repo.lower(): raise ValueError('Checkout origin does not match repository')
        if c.command(['git','-C',str(directory),'status','--porcelain']).strip(): raise ValueError('Existing checkout has local work; refusing to overwrite it')
    else:
        run('git','clone','--',expected,str(directory))
    # Configure identity only in this managed checkout, not globally.
    email=user.get('email') or f"{user['id']}+{user['login']}@users.noreply.github.com"
    run('git','config','--local','user.name',user.get('name') or user['login'],cwd=directory)
    run('git','config','--local','user.email',email,cwd=directory)
    # Empty repos need a base ref before a bootstrap PR can be created.
    refs=c.command(['git','-C',str(directory),'ls-remote','--refs','origin']).strip()
    local_head=subprocess.run(['git','-C',str(directory),'rev-parse','--verify','HEAD'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    if not refs and not local_head:
        run('git','check-ref-format','--branch',branch,cwd=directory)
        run('git','symbolic-ref','HEAD',f'refs/heads/{branch}',cwd=directory)
        (directory/'README.md').write_text(f'# {repo.split("/")[1]}\n\nRepository initialized for its standardization PR.\n')
        run('git','add','--','README.md',cwd=directory)
        run('git','commit','-s','-m','Initialize empty repository',cwd=directory)
        # No force; a concurrent first push wins and setup fails closed.
        run('git','push','--set-upstream','origin',f'HEAD:refs/heads/{branch}',cwd=directory)
    elif not refs and local_head:
        # Resume only our exact seed commit, never push an unrelated checkout.
        msg=c.command(['git','-C',str(directory),'log','-1','--format=%s']).strip()
        count=c.command(['git','-C',str(directory),'rev-list','--count','HEAD']).strip()
        if msg!='Initialize empty repository' or count!='1': raise ValueError('Remote empty but checkout has unrelated commits')
        run('git','push','--set-upstream','origin',f'HEAD:refs/heads/{branch}',cwd=directory)
    else:
        # Onboarding must not overwrite or adopt an arbitrary local branch.
        current=c.command(['git','-C',str(directory),'branch','--show-current']).strip()
        if current!=branch: raise ValueError(f'Checkout is on {current!r}, expected {branch!r}')
        run('git','pull','--ff-only','origin',branch,cwd=directory)
        if c.command(['git','-C',str(directory),'rev-parse','HEAD']).strip()!=c.command(['git','-C',str(directory),'rev-parse','FETCH_HEAD']).strip():
            raise ValueError('Local checkout is ahead of the remote; refusing to adopt it')


def project_for(repo, owner, config, number=None):
    import management
    title=f'AutoController · {repo}'
    if number is not None:
        # An existing owner Project chosen by number: read it (never create), and refuse a closed or assigned one.
        p=gh('project','view',str(number),'--owner',owner,'--format','json')
        if not isinstance(p,dict) or p.get('closed'): raise ValueError('Project is closed or not readable; choose an open Project')
    else:
        data=gh('project','list','--owner',owner,'--format','json','--limit',str(management.PROJECT_LIST_LIMIT),'--closed')
        projects=data.get('projects')
        if not isinstance(projects,list) or data.get('totalCount',len(projects))>len(projects): raise ValueError('Project list truncated; refusing possible duplicate')
        matches=[p for p in projects if p.get('title')==title]
        if len(matches)>1 or (matches and matches[0].get('closed')): raise ValueError('Ambiguous or closed onboarding Project; resolve in GitHub')
        p=matches[0] if matches else gh('project','create','--owner',owner,'--title',title,'--format','json')
    number=int(p['number'])
    if any(str(x.get('project_owner','')).lower()==owner.lower() and x.get('project_number')==number for x in config['projects']):
        raise ValueError('Project is already assigned to another repository')
    project=c.GitHubProject(repo,owner,number)
    # Reject contamination by another repository BEFORE linking or any other
    # mutation (ordinary controller filters foreign issues but onboarding never
    # adopts a shared project).
    for item in project.all_items():
        content=item.get('content') or {}
        if content.get('type','').lower()=='issue' and not c.normalize_project_item(item,repo):
            raise ValueError('Existing Project contains issues from another repository')
    c.command(['gh','project','link',str(number),'--owner',owner,'--repo',repo],timeout=120)
    project.ensure_metadata()
    return project,p.get('url') or gh('project','view',str(number),'--owner',owner,'--format','json')['url']


REQUIRED_CHECK='required'
RULESET_NAME='AutoController required check'
# GitHub Actions app: the only check source onboarding asks a ruleset to accept.
GITHUB_ACTIONS_INTEGRATION_ID=15368


def _detail(exc):
    return ' '.join(str(exc).split())[:200]


def _unverified(branch, check, detail=''):
    # Onboarding may already have patched has_issues or pushed a seed commit, so never claim nothing changed.
    extra=f' ({detail})' if detail else ''
    return ValueError(f"Default branch '{branch}' protection could not be verified unambiguously for status check '{check}'{extra}. Owner action: check branch protection and rulesets for '{branch}' in GitHub so status check '{check}' is required, then rerun onboarding. Branch protection and rulesets were not changed.")


def _classic_enforces(summary, branch, check, admin):
    if summary['protected'] is False:
        return False
    protection=summary.get('protection')
    rsc=protection.get('required_status_checks') if isinstance(protection,dict) else None
    if not isinstance(rsc,dict): raise _unverified(branch,check)
    contexts=rsc.get('contexts',[]); checks=rsc.get('checks',[]); level=rsc.get('enforcement_level')
    if not isinstance(contexts,list) or not isinstance(checks,list) or not isinstance(level,str): raise _unverified(branch,check)
    names=set()
    for name in contexts:
        if not isinstance(name,str): raise _unverified(branch,check)
        names.add(name)
    for entry in checks:
        if not isinstance(entry,dict) or not isinstance(entry.get('context'),str): raise _unverified(branch,check)
        names.add(entry['context'])
    if check not in names: return False
    # Classic 'non_admins' exempts admins, so it cannot be relied on for an admin account.
    return level=='everyone' or (level=='non_admins' and not admin)


def _rulesets_enforce(repo, branch, check, enc):
    enforcing=False
    try:
        rules=c.gh_api_pages(f'repos/{repo}/rules/branches/{enc}?per_page=100',max_items=1000)
    except c.GitHubRateLimited:
        raise
    except c.ControllerError as exc:
        raise _unverified(branch,check,_detail(exc)) from exc
    for rule in rules:
        if not isinstance(rule,dict) or not isinstance(rule.get('type'),str): raise _unverified(branch,check)
        if rule['type']!='required_status_checks': continue
        # Rule objects carry the ruleset they came from (GitHub's rules/branches response shape).
        rid=rule.get('ruleset_id')
        if not isinstance(rid,int) or isinstance(rid,bool): raise _unverified(branch,check)
        params=rule.get('parameters')
        rows=params.get('required_status_checks') if isinstance(params,dict) else None
        if not isinstance(rows,list): raise _unverified(branch,check)
        names=[]
        for entry in rows:
            if not isinstance(entry,dict) or not isinstance(entry.get('context'),str): raise _unverified(branch,check)
            names.append(entry['context'])
        if check not in names: continue
        try:
            rs=gh('api',f'repos/{repo}/rulesets/{rid}')
        except c.GitHubRateLimited:
            raise
        except c.ControllerError as exc:
            raise _unverified(branch,check,_detail(exc)) from exc
        bypass=rs.get('current_user_can_bypass') if isinstance(rs,dict) else None
        if not isinstance(bypass,str): raise _unverified(branch,check)
        # 'always', 'pull_requests_only' and 'exempt' let this account skip the check.
        if rs.get('enforcement')=='active' and bypass=='never': enforcing=True
    return enforcing


def protection_state(repo, branch, check, admin):
    """Read-only: 'enforced' when classic protection or an active ruleset requires `check` for this account.

    Classic enforcement is decided first: a branch it already enforces is not blocked by an unrelated
    ambiguous rules response. Without classic enforcement, rulesets must read unambiguously.
    """
    enc=quote(branch,safe='')
    try:
        summary=gh('api',f'repos/{repo}/branches/{enc}')
    except c.GitHubRateLimited:
        raise
    except c.ControllerError as exc:
        raise _unverified(branch,check,_detail(exc)) from exc
    if not isinstance(summary,dict) or not isinstance(summary.get('protected'),bool): raise _unverified(branch,check)
    if _classic_enforces(summary,branch,check,admin): return 'enforced'
    return 'enforced' if _rulesets_enforce(repo,branch,check,enc) else 'missing'


def add_required_check_ruleset(repo, branch, check):
    """The only mutation onboarding makes to protection: one additive POST. Existing rules are never edited."""
    body={'name':RULESET_NAME,'target':'branch','enforcement':'active','bypass_actors':[],
          'conditions':{'ref_name':{'include':[f'refs/heads/{branch}'],'exclude':[]}},
          'rules':[{'type':'required_status_checks','parameters':{'strict_required_status_checks_policy':False,
                    'do_not_enforce_on_create':False,
                    'required_status_checks':[{'context':check,'integration_id':GITHUB_ACTIONS_INTEGRATION_ID}]}}]}
    # The JSON body goes through stdin (--input -) and the shared GitHub budget, like every other gh call.
    try:
        c.command(['gh','api','--method','POST',f'repos/{repo}/rulesets','--input','-'],timeout=120,input=json.dumps(body))
    except c.GitHubRateLimited:
        raise  # a throttle is not a refused ruleset: the caller waits and reruns, nothing was decided
    except c.ControllerError as exc:
        detail=_detail(exc)
        if 'timed out' in str(exc).lower() or 'timeout' in str(exc).lower():
            raise ValueError(f"Adding ruleset '{RULESET_NAME}' on '{branch}' did not complete ({detail}). If ruleset '{RULESET_NAME}' now exists in GitHub (a lost response), rerun onboarding. Otherwise owner action: enable rulesets for this repository or require status check '{check}' manually, then rerun onboarding.") from exc
        raise ValueError(f"GitHub refused to add ruleset '{RULESET_NAME}' on '{branch}' ({detail[:400]}). If ruleset '{RULESET_NAME}' now exists in GitHub (a lost response), rerun onboarding. Otherwise owner action: enable rulesets for this repository (plan or visibility may not allow them), or require status check '{check}' manually, then rerun onboarding.") from exc


def warn_if_not_enforced(entry):
    """Read-only check for an already enrolled repository on resume. Never prompts and never writes.

    Ordinary verification failures warn on stderr. A throttle interrupts resume so the operator can
    retry after cooldown, without treating it as evidence that protection is missing.
    """
    repo=entry['repo']; check=entry.get('required_check',REQUIRED_CHECK)
    try:
        branch=entry.get('base_branch') or 'main'
        info=gh('api',f'repos/{repo}')
        if not isinstance(info,dict): raise _unverified(branch,check)
        admin=bool((info.get('permissions') or {}).get('admin'))
        state=protection_state(repo,branch,check,admin)
    except c.GitHubRateLimited:
        raise
    except (ValueError,c.ControllerError,lifecycle.LifecycleError) as exc:
        print(f"WARNING: could not verify that '{repo}' still requires status check '{check}': {_detail(exc)}. Rerunning onboarding will not add protection to an enrolled repository; check branch protection in GitHub.",file=sys.stderr)
        return
    if state!='enforced':
        print(f"WARNING: default branch '{branch}' of '{repo}' no longer requires status check '{check}' for this account. Rerunning onboarding will not add protection to an enrolled repository; require the check in GitHub (branch protection or a ruleset). The controller does not re-check protection continuously.",file=sys.stderr)


def ensure_release_blocker_label(repo):
    """Onboarding's use of the shared provisioning in release_policy; the controller uses the same function."""
    releases.ensure_release_blocker_label(repo, c.gh_api_pages, c.command)


def ensure_required_check(repo, branch, check, permissions, ask=input, add_ruleset=False):
    """Fail closed unless the default branch requires `check`. Adds one ruleset only with explicit consent and admin rights."""
    admin=bool(permissions.get('admin'))
    if protection_state(repo,branch,check,admin)=='enforced':
        print(f"Default branch '{branch}' enforces required check '{check}'.")
        return
    if not admin:
        raise ValueError(f"Default branch '{branch}' does not enforce status check '{check}' for this account. Owner action: ask a repository admin to require it (branch protection that includes admins, or an active ruleset without bypass for this account), then rerun onboarding. Branch protection and rulesets were not changed.")
    # A same-named ruleset that is not enforcing was disabled or changed by the owner; never edit it.
    try:
        listed=c.gh_api_pages(f'repos/{repo}/rulesets?includes_parents=false&per_page=100')
    except c.GitHubRateLimited:
        raise
    except c.ControllerError as exc:
        raise _unverified(branch,check,_detail(exc)) from exc
    owned=[r for r in listed if isinstance(r,dict) and r.get('name')==RULESET_NAME]
    if owned: raise ValueError(f"Ruleset '{RULESET_NAME}' exists but does not enforce '{check}' on '{branch}'. Onboarding will not modify it. Owner action: re-enable it with no bypass for this account, or delete it, then rerun onboarding. Branch protection and rulesets were not changed.")
    # Agent guard: an OpenCode session may read protection (above) but must never consent to a write.
    lifecycle.refuse_agent(os.environ,'adding a protection ruleset')
    prompt=(f"Default branch '{branch}' does not require status check '{check}'. Onboarding can add a new repository ruleset "
            f"named '{RULESET_NAME}' on refs/heads/{branch} that requires '{check}' from GitHub Actions, with no bypass actors. "
            "Existing branch protection and rulesets stay unchanged. Add it? [y/N] ")
    if add_ruleset:
        # Explicit consent given on the command line (--add-ruleset), so the prompt is not shown.
        answer='y'
    else:
        try:
            answer=ask(prompt)
        except EOFError:
            answer=''
    if str(answer).strip().lower() not in ('y','yes'):
        raise ValueError(f"Default branch '{branch}' is not enforced; owner declined adding protection. Branch protection and rulesets were not changed. Owner action: require status check '{check}' on '{branch}' in GitHub, then rerun onboarding.")
    add_required_check_ruleset(repo,branch,check)
    if protection_state(repo,branch,check,admin)!='enforced':
        raise ValueError(f"Ruleset '{RULESET_NAME}' was submitted but GitHub does not show '{branch}' enforcing '{check}'. Owner action: inspect rulesets for this repository in GitHub, then rerun onboarding. Onboarding made no other protection change.")
    print(f"Default branch '{branch}' enforces required check '{check}'.")


TRUSTED_ASSOCIATIONS={'OWNER','MEMBER','COLLABORATOR'}


def find_or_create_bootstrap(repo, number, user):
    title='Repository bootstrap: Golden Standard v'+VERSION
    marker=f'<!-- autocontroller-bootstrap:v{VERSION} -->'
    issues=c.gh_api_pages(f'repos/{repo}/issues?state=all&per_page=100',max_items=10000)
    viewer_id=user.get('id')
    def own(issue):
        # The account that onboarding authenticated as may have a non-trusted association
        # (for example a private-org member shown as CONTRIBUTOR). Its own marker issue is
        # matched by numeric account id, which an outsider cannot reproduce.
        author=issue.get('user') or {}
        return viewer_id is not None and author.get('id') is not None and str(author['id'])==str(viewer_id)
    def bootstraps(issue):
        # An open bootstrap for another standard version is still this repository's bootstrap: adopt it, never add a
        # second. A closed one for another version is history: the new bootstrap covers the whole current standard.
        body=issue.get('body') or ''
        return marker in body or (issue.get('state')=='open' and re.search(r'<!-- autocontroller-bootstrap:v[0-9]+ -->',body) is not None)
    # Marker text is attacker-controlled on a public repository. Only issues written
    # by trusted members, or by this exact authenticated account, may be adopted.
    matches=[i for i in issues if not i.get('pull_request') and bootstraps(i)
             and (str(i.get('author_association') or '').upper() in TRUSTED_ASSOCIATIONS or own(i))]
    if len(matches)>1 or (matches and matches[0].get('state')!='open'):
        raise ValueError('Multiple or closed bootstrap issues found; refusing to assume a previous bootstrap was verified')
    if matches: return int(matches[0]['number'])
    body=(marker+'\n\nFirst required engineering task for this repository. Adapt repository-specific agent contracts, reproducible mise tooling, required PR/default-branch CI, native release qualification and Renovate to the packaged golden standard. Preserve existing features and protections. No unrelated changes, direct merges, release publication or fabricated evidence. Finish through one independently reviewed PR with genuine tests. The controller supplies the authoritative versioned standard in its work prompt.')
    i=gh('api','--method','POST',f'repos/{repo}/issues','-f',f'title={title}','-f',f'body={body}')
    return int(i['number'])


def import_issues(project):
    """Import only issues written by trusted repository members.

    Public repositories accept issues from anyone; an outsider's issue must never
    be auto-scheduled. Missing or unknown author_association fails closed.
    """
    seen={i['number'] for i in (c.normalize_project_item(r,project.repo) for r in project.all_items()) if i}
    issues=c.gh_api_pages(f'repos/{project.repo}/issues?state=open&per_page=100',max_items=10000)
    for issue in issues:
        if issue.get('pull_request') or issue['number'] in seen or releases.is_renovate_identity(issue.get('user')): continue
        if str(issue.get('author_association') or '').upper() not in TRUSTED_ASSOCIATIONS: continue
        c.command(['gh','project','item-add',str(project.number),'--owner',project.owner,'--url',issue['html_url']],timeout=120)


def onboard(url=None, *, yes=False, add_ruleset=False, project_number=None):
    # #127 R4: onboarding writes config.json and controller.db. A pending version transition refuses before any remote
    # mutation or local write (the same check the web and the settings writes use).
    lifecycle.refuse_while_transition_pending(ROOT, 'onboarding')
    binary=opencode_binary()
    user=authorize()
    requested=repo_url(url or input('GitHub repository URL: '))
    config=c.json_read(CONFIG,c.json_read(ROOT/'config.example.json'))
    existing=next((x for x in config['projects'] if x['repo'].lower()==requested.lower()),None)
    if existing:
        if not existing.get('enabled',True): raise ValueError('Repository already configured but disabled; refusing to change its state.')
        warn_if_not_enforced(existing)
        print('Repository already configured. Resuming service.')
        run('systemctl','--user','enable','--now','autocontroller-runtime.service')
        run('systemctl','--user','enable','--now','autocontroller.service'); return existing['repo']
    # Show the material authorization once, before any remote mutation.
    print(f'AutoController will clone {requested}, create a dedicated GitHub Project, import open issues authored by the owner, members or collaborators, create a bootstrap issue, and autonomously run AI coding sessions and merge reviewed green PRs. Onboarding verifies that the default branch requires the \'required\' status check and adds a ruleset only with separate consent. Onboarding also creates the `release-blocker` label if it is absent. Existing branch protection is never weakened. An empty repository will receive a minimal first commit. AI and CI can incur costs.')
    if not yes and input('Enable autonomous development? [y/N] ').strip().lower() not in ('y','yes'): raise ValueError('Setup cancelled; no repository mutation performed.')
    # Start the managed runtime only if no server answers (a local user unit, no GitHub mutation), then check
    # its pinned version before repo_details, which may PATCH has_issues, and before any checkout. An idle runtime
    # that serves older roles is restarted first (N1), so the preflight sees the roles the wizard set.
    info=ensure_runtime(binary)
    if reload_stale_roles(binary): info=_api_get(binary,'/api/info')  # a restart makes the earlier probe stale
    runtime_preflight(binary,info=info)
    info,repo,branch,method=repo_details(requested)
    if any(x['repo'].lower()==repo.lower() for x in config['projects']): raise ValueError('Repository already configured under canonical identity')
    # Bootstrap targets the packaged standard, so a repository that already follows a newer one must not be lowered.
    applied=controller_standard.repository_version(repo,branch)
    if applied is None: raise ValueError(f'{bootstrap_policy.MARKER} on {branch} is not a Golden Standard version; correct it before onboarding.')
    if applied>int(VERSION): raise ValueError(f'The repository follows Golden Standard v{applied}, newer than the installed v{VERSION}. Update AutoController first.')
    name=repo_key(repo); directory=Path.home()/'repositories'/name
    create_checkout(repo,branch,directory,user)
    # The five native roles must match at this checkout's location before anything is enabled.
    runtime_preflight(binary,directory)
    # Controller-owned gate: work is unblocked only once the default branch requires the check.
    ensure_required_check(repo,branch,REQUIRED_CHECK,info.get('permissions') or {},add_ruleset=add_ruleset)
    owner=info['owner']['login']
    project,project_url=project_for(repo,owner,config,number=project_number)
    bootstrap=find_or_create_bootstrap(repo,project.number,user)
    # Onboarding created or verified this issue itself, so it admits it explicitly
    # instead of depending on the author_association import rule. Idempotent on resume.
    if project.item(bootstrap) is None:
        c.command(['gh','project','item-add',str(project.number),'--owner',project.owner,'--url',f'https://github.com/{repo}/issues/{bootstrap}'],timeout=120)
    import_issues(project)
    if project.item(bootstrap) is None: raise ValueError('Bootstrap is not present in the dedicated Project')
    # Release gates fail closed on a missing label, so it exists before the repository is configured.
    ensure_release_blocker_label(repo)
    cfg={'name':name,'enabled':True,'repo':repo,'directory':str(directory),'base_branch':branch,
         'project_owner':owner,'project_number':project.number,'required_check':REQUIRED_CHECK,
         'required_workflow':'required.yml','merge_method':method,'bootstrap_issue':bootstrap,'standard_version':VERSION,
         'release':{'enabled':True,'workflow':'release.yml','strategy':'tag_workflow','maintenance_days':14,'maintenance_min_renovate_prs':3,'required_assets':[],'blocker_label':'release-blocker'}}
    config.setdefault('state_dir',str(ROOT/'state'));config.setdefault('wrapper',str(ROOT/'opencode-project-safe.py'))
    config['projects'].append(cfg)
    c.validate_config(config)
    # Adding a repository restarts the service via its graceful checkpoint logic.
    # Existing production configuration is never overwritten by install.sh.
    c.json_atomic(CONFIG,config)
    # The runtime starts first so the controller's native roles and quota probes find a live server.
    run('systemctl','--user','enable','autocontroller-runtime.service')
    run('systemctl','--user','restart','autocontroller-runtime.service')
    run('systemctl','--user','enable','autocontroller.service')
    run('systemctl','--user','restart','autocontroller.service')
    print(f'\nOnboarded {repo}. Bootstrap issue: https://github.com/{repo}/issues/{bootstrap}\nBacklog: {project_url}\nEnable Renovate for this repository: https://github.com/apps/renovate\nUse autocontroller status and autocontroller logs to monitor startup. Add future real GitHub Issues to this Project; no manual Ready state is needed.')
    return repo


def install_root_arg(value):
    """--install-root DIR (update/rollback --recover, and update): an existing directory with config.json and VERSION or rollback/."""
    path=Path(value).expanduser().resolve()
    if not path.is_dir() or not (path/'config.json').is_file() or not ((path/'VERSION').exists() or (path/'rollback').is_dir()):
        raise ValueError('--install-root must name an existing install directory (config.json and VERSION or rollback/)')
    return path


def lifecycle_action(action, args):
    """update/rollback: agent refusal first, then confirmation, then locks inside lifecycle.operation."""
    lifecycle.refuse_agent(os.environ, action)
    if args.recover:
        if args.tag: raise ValueError('--tag does not apply to --recover')
        root=args.install_root or ROOT
        # #127 V2 (item 3): the real per-user unit dir, so an interrupted transition's links are handled.
        return lifecycle.recover(root,yes=args.yes,environ=os.environ,drain_timeout=args.drain_timeout,
                                 health_seconds=args.health_seconds,unit_dir=unit_and_bin_dirs()[0])
    if action=='rollback':
        if args.tag: raise ValueError('--tag applies to update only')
        return lifecycle.rollback(ROOT,yes=args.yes,environ=os.environ,health_seconds=args.health_seconds,
                                  drain_timeout=args.drain_timeout,unit_dir=unit_and_bin_dirs()[0],
                                  restore_state=args.restore_state,record=True)
    tag=args.tag
    if tag is not None and not releases.version(tag): raise ValueError('--tag must be a stable vX.Y.Z release')
    # #127 V2: `update --install-root DIR` targets DIR (validated by install_root_arg). Without it, the release this
    # command belongs to (ROOT) is the target, as before. Every target-relative path is read from the target.
    target=args.install_root or ROOT
    config=c.json_read(target/'config.json',c.json_read(ROOT/'config.example.json'))
    repo=config.get('update_repository','bigtcze/autocontroller')
    if not isinstance(repo,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*',repo):
        raise ValueError('update_repository must be OWNER/REPOSITORY')
    unit_dir,_bin_dir=unit_and_bin_dirs()
    return lifecycle.update(target,repo,gh=lifecycle.LiveGitHub(),tag=tag,yes=args.yes,environ=os.environ,
                            health_seconds=args.health_seconds,unit_dir=unit_dir,
                            enforce_v2_floor=args.install_root is not None,  # plain `update` is unchanged
                            retire_legacy_sessions=args.retire_legacy_sessions,record=args.install_root is None)


def unit_and_bin_dirs():
    home=Path.home()
    return home/'.config/systemd/user', home/'.local/bin'


def uninstall_action(args):
    """Guard first (inside lifecycle.uninstall, before any prompt), then the operation."""
    unit_dir,bin_dir=unit_and_bin_dirs()
    return lifecycle.uninstall(ROOT,unit_dir=unit_dir,bin_dir=bin_dir,environ=os.environ,yes=args.yes,purge=args.purge,
                               drain_timeout=args.drain_timeout)


def remove_action(args):
    """Guard first (inside lifecycle.remove, before any prompt), then the operation."""
    if not args.url: raise ValueError('remove needs a repository URL or OWNER/REPOSITORY')
    return lifecycle.remove(ROOT,args.url,environ=os.environ,yes=args.yes,force=args.force,
                            delete_local_data=args.delete_local_data,drain_timeout=args.drain_timeout)


def memory_inspect_action(args):
    """Read-only: state/memory metrics and version; --query performs one GET /search. Never a write."""
    import memory as learning
    if not args.url: raise ValueError('memory inspect needs OWNER/REPOSITORY')
    repo=lifecycle.canonical_repo(args.url)
    try:
        lines=learning.inspect(ROOT/'state',repo,query=args.query,shared=args.shared)
    except (learning.MemoryError,ValueError,OSError,KeyError,TypeError) as exc:
        raise lifecycle.LifecycleError(f'memory inspect could not reach Engram: {exc}') from exc
    print('\n'.join(lines))


def roles_action(argv):
    """Per-role model and reasoning variant in controller.db. Writes need a normal terminal (refuse_agent)."""
    import storage
    import agent_roles
    parser=argparse.ArgumentParser(prog='autocontroller roles')
    sub=parser.add_subparsers(dest='verb')
    sub.add_parser('list')
    setter=sub.add_parser('set')
    setter.add_argument('role',choices=agent_roles.ROLES)
    setter.add_argument('model')
    setter.add_argument('--variant')
    clearer=sub.add_parser('clear')
    clearer.add_argument('role',choices=agent_roles.ROLES)
    args=parser.parse_args(argv)
    db=ROOT/'state'/storage.DB_NAME
    if args.verb in (None,'list'):
        rows=storage.read_role_models(db)
        for role in agent_roles.ROLES:
            row=rows.get(role)
            if row is None: print(f'{role}: (runtime default)')
            else: print(f"{role}: {row['model']}" + (f" variant={row['variant']}" if row['variant'] else ''))
        print('Changes take effect after: systemctl --user restart autocontroller-runtime.service')
        return
    lifecycle.refuse_agent(os.environ,'roles '+args.verb)
    lifecycle.write_role(ROOT, args.role, args.model if args.verb=='set' else None, getattr(args,'variant',None))
    print(f'{args.role}: ' + (f'{args.model}' + (f' variant={args.variant}' if args.variant else '') if args.verb=='set' else '(runtime default)'))
    print('Changes take effect after: systemctl --user restart autocontroller-runtime.service')


def status_action(project=None):
    """Read-only summary, then the existing systemctl status output.

    With a project name or repository, prints only that project's read-only diagnostics.
    An unreadable unit state prints `service: unknown` and does not raise: status is a report, and the
    systemctl status output below still shows what the unit is doing. Only the summary line changes.
    """
    if project is not None: return project_status_action(project)
    unit=unit_or_none()
    active=None if unit is None else lifecycle.needs_stop(unit)
    for line in lifecycle.status_lines(ROOT,active=active,unit=unit): print(line)
    run('systemctl','--user','status','autocontroller.service','--no-pager')


def unit_or_none():
    """The controller unit state, or None when it cannot be read (unknown; never inferred as stopped)."""
    try:
        return lifecycle.unit_state()
    except lifecycle.LifecycleError:
        return None


def engram_section(unit):
    """Full Engram diagnostics lines (doctor, memory) for the given unit state, and the parsed diagnostics dict."""
    d=lifecycle.engram_diagnostics(ROOT,unit=unit)
    return lifecycle.engram_lines(d,detail=True), d


def memory_action():
    """`memory`: the read-only Engram diagnostics first, then the existing explicit functional check (memory.py --health)."""
    lines,_=engram_section(unit_or_none())
    for line in lines: print(line)
    run(sys.executable,str(ROOT/'memory.py'),'--health')


def project_lines(d):
    """Human-readable lines for one project_diagnostics dict (the CLI renders; lifecycle decides)."""
    proj=d['project']; task=d['task']; ex=d['execution']; wait=d['waiting']; prog=d['progress']
    def age(a): return 'unknown' if a['at'] is None else f"{a['at']} ({a['age_seconds']}s ago)"
    lines=[f"project {proj['name']} ({proj['repo']}): {'enabled' if proj['enabled'] else 'disabled'}",
           f"state: {d['state']}"]
    if d['controller_db']!='readable':
        # Evidence is unavailable: the unknown reason replaces every section that needs controller.db.
        unknown=f"unknown (controller.db {d['controller_db']})"
        lines+=[f"task: {unknown}", f"execution: {unknown}", f"waiting: {unknown}",
                f"last progress: {unknown}", f"recovery: {unknown}"]
        lines.append(f"next step: {d['next_step']}")
        return lines
    lines.append(f"task: {'none' if task is None else ' '.join(f'{k}={task[k]}' for k in ('kind','number','phase','pr_number') if task.get(k) is not None)}"
                 + ('' if task is None or not task.get('url') else f" url={task['url']}"))
    if ex['pending']:
        lines.append(f"execution: pending wrapper marker status={ex['status']} title={ex['title']} session_id={ex['session_id']} "
                     f"started={age(ex['started'])} last_resume={age(ex['last_resume'])} resume_attempts={ex['resume_attempts']}")
        lines.append(f"guard process: {ex['guard']} ({ex['assessment']})")
    else:
        lines.append('execution: no pending wrapper marker')
    lines.append('opencode: state read from the runtime active-session list (read-only; see the state line)')
    if wait['task_retry']: lines.append(f"waiting: task retry until {wait['task_retry']['until']} ({wait['task_retry']['remaining_seconds']}s left): {wait['task_retry']['reason']}")
    if wait['worker_backoff']: lines.append(f"waiting: worker backoff until {wait['worker_backoff']['until']} ({wait['worker_backoff']['remaining_seconds']}s left): {wait['worker_backoff']['reason']}")
    if wait['shared_ai_quota_blocked']: lines.append('waiting: shared AI availability check is pending')
    if d['drain']['requested']: lines.append(f"drain: requested (live={d['drain']['live']}, install-wide)")
    if d['unsafe_process_group']: lines.append(f"unsafe process group: {d['unsafe_process_group']['pgid']}")
    if d['memory_interrupt_pending']: lines.append('memory interrupt: pending')
    lines.append(f"last progress: task started {age(prog['task_started'])}; marker last resume {age(prog['marker_last_resume'])}; "
                 f"checkpointed {age(prog['marker_checkpointed'])}; settled {age(prog['marker_settled'])}")
    notice=prog['newest_notice']
    lines.append('newest notice: none' if notice is None else f"newest notice: {notice['message']} ({age(notice)})")
    rec=d['recovery']
    lines.append('recovery: none' if rec is None else f"recovery: count={rec['count']} fresh_root_due={rec['fresh_root_due']} phase={rec['phase']}")
    req=d['recovery_request']
    if req['pending']:
        r=req['request']
        lines.append('recovery request: pending' + ('' if r['valid'] else ' (malformed; the controller rejects it)')
                     + f" requested {age(r)}")
    result=req['latest_result']
    if result: lines.append(f"recovery result: {result.get('status')} at {result.get('at')}: {result.get('message')}")
    lines.append(f"next step: {d['next_step']}")
    return lines


def recover_action(project, *, yes=False, environ=None, ask=input, clock=time.monotonic, sleep=time.sleep):
    """`recover <project>`: submit one operator request, then wait a bounded time for the running controller's outcome.

    The request is only written (lifecycle.submit_project_recovery); the controller alone stops the owned execution.
    Shared gates (quota, drain, GitHub cooldowns, CI and review evidence) are never bypassed.
    """
    lifecycle.refuse_agent(os.environ if environ is None else environ,'recover')
    entry=lifecycle.resolve_project(ROOT,project)
    name=entry['name']
    lifecycle.confirm(f'recover {name}: stop its owned OpenCode execution and resume the same task',yes=yes,ask=ask)
    submitted=lifecycle.submit_project_recovery(ROOT,project)
    state_dir=ROOT/'state'
    deadline=clock()+lifecycle.RECOVERY_WAIT_SECONDS
    while True:
        result=lifecycle.read_recovery_result(state_dir,name)
        if result and result.get('nonce')==submitted['nonce'] and result.get('status') in ('completed','failed','rejected'):
            return f"recovery {result['status']}: {result.get('message','')}"
        if clock()>=deadline: break
        sleep(lifecycle.RECOVERY_POLL_SECONDS)
    if not lifecycle.controller_running(ROOT):
        return ('recovery request is pending, but the controller does not appear to be running; it is processed when the '
                f'controller starts. Check: autocontroller status {name}')
    return f'recovery request pending; check: autocontroller status {name}'


APPLY_RECORD = 'apply.json'
APPLY_SCHEMA = 1


def _write_apply(state_dir: Path, status: str, message: str, at: float, restarted: list[str] | None = None):
    """state/apply.json, atomically, 0600. The web status route reads this record; nothing else writes it."""
    import management
    record = {'schema': APPLY_SCHEMA, 'status': status, 'message': message, 'at': at}
    if restarted is not None:
        record['restarted'] = restarted  # the web waits only for these (#288)
    text = json.dumps(record, sort_keys=True) + '\n'
    management._write_private(state_dir / APPLY_RECORD, text)


def apply_action(*, yes=False, environ=None, ask=input, clock=time.time, sleep=time.sleep, health_seconds=30):
    """`apply`: make reload-requiring config and role changes take effect now.

    Refuses inside an agent session, confirms (--yes skips), then runs under lifecycle.operation (lifecycle.lock waits,
    onboarding.lock fails fast). Controller running (a live ready.json, or state/controller.lock held, including while it
    starts or stops; undecidable lock state counts as running): the controller is stopped at once, with no drain (#338;
    a running session is interrupted and its checkpoint kept), then the existing verified start of runtime and
    controller. Controller not running: only the runtime is restarted (when active, so roles reload) and the config
    applies at the next start. Every outcome is recorded in state/apply.json (applying -> applied|failed).
    """
    lifecycle.refuse_agent(os.environ if environ is None else environ, 'apply')
    lifecycle.confirm('apply: stop the running controller now, without a drain (a running session is interrupted and '
                      'recovered after the restart), restart it and reload the runtime',
                      yes=yes, ask=ask)
    state_dir = ROOT / 'state'
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # An apply that began (this process wrote `applying`) ends as `applied` or `failed`, and any exit after that point
    # is recorded as failed, then re-raised. A failure before this process wrote `applying` (for example a lock that
    # another apply holds) only re-raises: it must not overwrite the in-progress apply.json of that other process.
    began = False
    try:
        with lifecycle.operation(ROOT):
            # #127 R4 (G2): a pending transition refuses before the apply record is written and before any systemctl
            # call. This runs under lifecycle.lock, which the shared check ignores (its own reason, not a transition).
            lifecycle.refuse_while_transition_pending(ROOT, 'apply')
            _write_apply(state_dir, 'applying', 'applying', clock())
            began = True
            message, restarted = _apply_under_lock(health_seconds=health_seconds, sleep=sleep, clock=clock)
            _write_apply(state_dir, 'applied', message, clock(), restarted)
    except BaseException as exc:
        if began:
            try:
                _write_apply(state_dir, 'failed', str(exc) or exc.__class__.__name__, clock())
            except OSError:
                pass  # the original failure is what the caller must see; an unwritable record is reported by status
        raise
    return message


def _apply_under_lock(*, health_seconds, sleep, clock) -> tuple[str, list[str]]:
    """The outcome message and the services this apply restarted (controller, runtime)."""
    running = lifecycle.controller_running(ROOT) or lifecycle.controller_lock_held(ROOT)
    if not running:
        runtime = lifecycle.unit_state(lifecycle.RUNTIME_UNIT)
        if runtime['ActiveState'] == 'active':
            if lifecycle.systemctl('restart', unit=lifecycle.RUNTIME_UNIT) != 0:
                raise lifecycle.LifecycleError('restarting the runtime service failed; nothing else changed')
            return ('runtime restarted to reload roles; the controller is not running, so config applies at its next '
                    'start (`autocontroller start`)'), ['runtime']
        return ('the controller is not running and the runtime is inactive; config applies at the next start '
                '(`autocontroller start`)'), []
    reasons = []
    lifecycle._stop_after_drain(ROOT, None, sleep, clock)  # #338: no drain, the controller is stopped at once
    if not lifecycle.verified(ROOT, active=True, health_seconds=health_seconds, sleep=sleep, clock=clock,
                              reasons=reasons):
        lifecycle._stop_unhealthy(ROOT)
        raise lifecycle.LifecycleError('apply restarted the services but they are not healthy: '
                                       + ('; '.join(reasons) or 'health check failed')
                                       + '; the services were stopped; inspect before retrying')
    return 'controller stopped, restarted and verified; config and roles applied', ['controller', 'runtime']


def project_status_action(project, *, doctor=False):
    """`status <project>` (read-only report) and `doctor <project>` (same report plus problems; nonzero when any)."""
    d=lifecycle.project_diagnostics(ROOT,project)
    for line in project_lines(d): print(line)
    if doctor:
        for problem in d['problems']: print(f'FAILED: {problem}')
        if d['problems']: raise lifecycle.LifecycleError(f"doctor found {len(d['problems'])} problem(s) for {d['project']['name']}")
        print(f"doctor: no problems for {d['project']['name']}")


def doctor_action(project=None):
    """Existing preflight and controller check, plus install integrity. Exits nonzero on any failure.

    With a project name or repository, only that project's read-only diagnostics run (no global checks).
    """
    if project is not None: return project_status_action(project,doctor=True)
    unit_dir,bin_dir=unit_and_bin_dirs()
    failures,warnings=lifecycle.diagnose(ROOT,unit_dir=unit_dir,bin_dir=bin_dir)
    unit=unit_or_none()
    engram_lines,engram=engram_section(unit)
    for line in engram_lines: print(line)
    if unit is None: print('engram expectation: unknown unit state; Engram is treated as expected to run')
    elif not lifecycle.engram_expected(unit): print('engram expectation: controller unit is inactive; Engram is controller-managed and not expected to run independently')
    failures+=lifecycle.engram_doctor_failures(engram,expected=lifecycle.engram_expected(unit))
    for line in warnings: print(f'warning: {line}')
    for line in failures: print(f'FAILED: {line}')
    run(sys.executable,str(ROOT/'managed_runtime.py'),'runtime','verify')
    binary=opencode_binary()
    for project in ((c.json_read(CONFIG) or {}).get('projects') or []):
        if project.get('enabled',True) and project.get('directory'):
            runtime_preflight(binary,Path(project['directory']).expanduser())
    run(sys.executable,str(ROOT/'autonomy-controller.py'),'--check')
    if failures: raise lifecycle.LifecycleError(f'doctor found {len(failures)} failure(s)')


def _positive_seconds(text: str) -> float:
    """argparse type for timeouts: a finite number greater than zero. NaN and inf would never end a wait."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f'not a number of seconds: {text!r}') from None
    if not (value == value and value not in (float('inf'), float('-inf'))) or value <= 0:
        raise argparse.ArgumentTypeError(f'must be finite and greater than 0: {text!r}')
    return value


ONBOARDING_SCHEMA = 1


def _write_onboarding(state_dir: Path, status: str, url, repo, message: str, at: float):
    """state/onboarding.json, atomically, 0600. Written only by `add` (running -> completed|failed); the web reads it."""
    import management
    text = json.dumps({'schema': ONBOARDING_SCHEMA, 'status': status, 'url': url, 'repo': repo,
                       'message': message, 'at': at}, sort_keys=True) + '\n'
    management._write_private(state_dir / management.ONBOARDING_RECORD, text)


def add_action(args, clock=time.time):
    """`add` under onboarding.lock (taken by the caller): record running, then completed or failed. A failure before
    this process wrote `running` cannot happen here, so the record is always this run's."""
    state_dir=ROOT/'state'; state_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    _write_onboarding(state_dir,'running',args.url,None,'running',clock())
    try:
        repo=onboard(args.url,yes=args.yes,add_ruleset=args.add_ruleset,project_number=args.project_number)
    except BaseException as exc:
        try:
            _write_onboarding(state_dir,'failed',args.url,None,str(exc) or exc.__class__.__name__,clock())
        except OSError:
            pass  # the original failure is what the caller must see
        raise
    _write_onboarding(state_dir,'completed',args.url,repo,f'onboarded {repo}',clock())


def _project_number_arg(text):
    """argparse type for --project-number: a positive integer (GitHub Project numbers start at 1)."""
    if not re.fullmatch(r'[1-9][0-9]{0,8}',str(text)):
        raise argparse.ArgumentTypeError(f'not a Project number: {text!r}')
    return int(text)


def main():
    if len(sys.argv)>1 and sys.argv[1]=='roles':
        os.umask(0o077); roles_action(sys.argv[2:]); return
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',nargs='?',default='add',choices=['add','status','logs','doctor','recover','memory','start','stop','update','rollback','uninstall','remove','apply'])
    parser.add_argument('url',nargs='?')
    parser.add_argument('subject',nargs='?',help='memory: "inspect" (read-only)')
    parser.add_argument('--query',help='memory inspect: one read-only search of the project memory')
    parser.add_argument('--shared',action='store_true',help='memory inspect: search the shared scope instead')
    parser.add_argument('--force',action='store_true',help='remove: allow removing a project with an in-flight cycle (state files are kept; its owned session is interrupted first, #328)')
    parser.add_argument('--delete-local-data',action='store_true',help='remove: also delete the clean, fully pushed checkout and its state/projects entry')
    parser.add_argument('--yes',action='store_true',help='skip the confirmation prompt (add/update/rollback/uninstall/apply)')
    parser.add_argument('--add-ruleset',action='store_true',help='add: consent to the required-check ruleset when the default branch does not enforce it')
    parser.add_argument('--project-number',type=_project_number_arg,default=None,help='add: use this existing owner Project (the onboarding Project is not created)')
    parser.add_argument('--tag',help='update to this stable vX.Y.Z release instead of the latest')
    parser.add_argument('--health-seconds',type=_positive_seconds,default=30,help='seconds the service must stay active after update/rollback (finite, > 0)')
    parser.add_argument('--purge',action='store_true',help='uninstall: also delete config.json and state/ (requires typing "purge")')
    parser.add_argument('--install-root',type=install_root_arg,default=None,help='update (with or without --recover) or rollback --recover: target this install directory (default: the release this command belongs to)')
    parser.add_argument('--recover',action='store_true',help='update/rollback: finish or undo an interrupted version transition (updates/transition.json)')
    parser.add_argument('--retire-legacy-sessions',action='store_true',help='update from a release before V2 with pending V1.1 work. Confirms that those personal OpenCode sessions are STOPPED (stop them there first: a session left running could work on the same checkout). V2 retires the markers at its next start; the personal OpenCode history is not migrated and each task restarts in a new managed session from its checkpoint')
    parser.add_argument('--restore-state',action='store_true',help='rollback only: also put the previous release\'s controller state back from its copy (local work and data since the update is lost)')
    parser.add_argument('--drain-timeout',type=_positive_seconds,default=lifecycle.DEFAULT_DRAIN_TIMEOUT,help='rollback/remove/uninstall/update --recover: seconds to wait for workers to drain before stopping (default 3600; finite, > 0). Ignored by plain update and apply, which stop at once without a drain (#338)')
    args=parser.parse_args()
    os.umask(0o077)
    if args.action=='add' and args.yes and args.url is None:
        raise ValueError('add --yes needs a repository URL: the URL prompt cannot be answered non-interactively')
    if args.action!='add' and (args.add_ruleset or args.project_number is not None):
        raise ValueError('--add-ruleset and --project-number apply only to add')
    if args.recover and args.action not in ('update','rollback'):
        raise ValueError('--recover applies to update and rollback only')
    if args.restore_state and args.action!='rollback':
        raise ValueError('--restore-state applies to rollback only')
    if args.restore_state and args.recover:
        raise ValueError('--restore-state does not apply to --recover (recover restores the copy the transition itself took)')
    if args.retire_legacy_sessions and not (args.action=='update' and not args.recover):
        raise ValueError('--retire-legacy-sessions applies only to a plain update')
    # #127 V2: --install-root also targets a plain `update` (not rollback, which keeps its own target).
    if args.install_root is not None and not ((args.recover and args.action in ('update','rollback'))
                                              or (args.action=='update' and not args.recover)):
        raise ValueError('--install-root applies only to update (with or without --recover) or rollback --recover')
    if args.action in ('update','rollback'):
        print(lifecycle_action(args.action,args)); return
    if args.action=='uninstall':
        print(uninstall_action(args)); return
    if args.action=='remove':
        print(remove_action(args)); return
    if args.action=='apply':
        if args.url is not None: raise ValueError('apply takes no arguments')
        print(apply_action(yes=args.yes)); return
    if args.action=='memory' and args.url=='inspect':
        # `memory inspect OWNER/REPO`: the subcommand takes the url slot, the repo takes subject.
        args.url=args.subject
        memory_inspect_action(args); return
    if args.action=='memory' and args.url is not None:
        raise ValueError('memory subcommand must be "inspect"')
    if args.action=='status': status_action(args.url);return
    if args.action=='logs': run('journalctl','--user','-u','autocontroller.service','-n','50','-f');return
    if args.action=='start':
        run('systemctl','--user','start','autocontroller-runtime.service')
        run('systemctl','--user','start','autocontroller.service'); return
    if args.action=='stop':
        run('systemctl','--user','stop','autocontroller.service')
        run('systemctl','--user','stop','autocontroller-runtime.service'); return
    if args.action=='memory': memory_action();return
    if args.action=='doctor': doctor_action(args.url);return
    if args.action=='recover':
        if args.url is None: raise lifecycle.LifecycleError('recover needs a project: autocontroller recover <project>')
        print(recover_action(args.url,yes=args.yes)); return
    # `add` is the only action left here. Refused inside an agent session before any state write (B1).
    lifecycle.refuse_agent(os.environ,'onboarding add')
    state_dir=ROOT/'state'; state_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (ROOT/'onboarding.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            # Another onboarding (or a settings write) holds the lock. Leave the record alone: a live `running` record
            # belongs to that run. The web's pre-check already refuses with 409 before this point (item 3).
            raise lifecycle.LifecycleError('another onboarding is running (onboarding.lock is held); retry later') from exc
        add_action(args)


if __name__=='__main__':
    try: main()
    except c.GitHubRateLimited as exc:
        print(f'AutoController: {exc}. Wait until the cooldown ends, then rerun the same command.',file=sys.stderr);sys.exit(1)
    except (ValueError, OSError, RuntimeError, c.ControllerError, subprocess.CalledProcessError, lifecycle.LifecycleError) as exc:
        print(f'AutoController: {exc}',file=sys.stderr);sys.exit(1)
