import os
import logging
from flask import Flask, render_template, request, redirect, url_for, flash, abort, Response, render_template_string
import ugit
import difflib

app = Flask(__name__)
app.config.from_object('config')

os.makedirs(app.config['REPOS_ROOT'], exist_ok=True)
logging.basicConfig(level=logging.INFO)

# вспомогательные функции 
def get_repo_root(repo_name):
    return os.path.join(app.config['REPOS_ROOT'], repo_name)

def repo_exists(repo_name):
    root = get_repo_root(repo_name)
    return os.path.isdir(os.path.join(root, '.ugit', 'objects'))

def get_repo_or_404(repo_name):
    if not repo_exists(repo_name):
        abort(404)
    return get_repo_root(repo_name)

def parse_diff_to_side_by_side(diff_text):
    lines = diff_text.split('\n') if diff_text else []
    result = []
    old_lineno = 0
    new_lineno = 0
    in_chunk = False
    for line in lines:
        if line.startswith('diff --git') or line.startswith('index ') or line.startswith('---') or line.startswith('+++'):
            result.append({'type': 'header', 'old_line': None, 'new_line': None, 'old_text': line, 'new_text': line})
            continue
        if line.startswith('@@'):
            parts = line.split('@@')
            if len(parts) >= 2:
                range_info = parts[1].strip()
                old_range, new_range = range_info.split(' ')[:2]
                old_lineno = int(old_range.split(',')[0][1:])
                new_lineno = int(new_range.split(',')[0][1:])
            in_chunk = True
            result.append({'type': 'chunk', 'old_line': None, 'new_line': None, 'old_text': line, 'new_text': line})
            continue
        if not in_chunk:
            result.append({'type': 'other', 'old_line': None, 'new_line': None, 'old_text': line, 'new_text': line})
            continue
        if line.startswith(' '):
            result.append({
                'type': 'context',
                'old_line': old_lineno,
                'new_line': new_lineno,
                'old_text': line[1:],
                'new_text': line[1:]
            })
            old_lineno += 1
            new_lineno += 1
        elif line.startswith('-'):
            result.append({
                'type': 'del',
                'old_line': old_lineno,
                'new_line': None,
                'old_text': line[1:],
                'new_text': ''
            })
            old_lineno += 1
        elif line.startswith('+'):
            result.append({
                'type': 'add',
                'old_line': None,
                'new_line': new_lineno,
                'old_text': '',
                'new_text': line[1:]
            })
            new_lineno += 1
        else:
            result.append({
                'type': 'other',
                'old_line': None,
                'new_line': None,
                'old_text': line,
                'new_text': line
            })
    return result

def generate_diff_text(old_content: bytes, new_content: bytes, filename: str) -> str:
    def try_decode(data: bytes):
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            return None

    old_text = try_decode(old_content)
    new_text = try_decode(new_content)

    if old_text is None or new_text is None:
        return 'Binary files differ'

    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    return ''.join(difflib.unified_diff(old_lines, new_lines, fromfile=filename, tofile=filename))

# маршруты
@app.route('/')
def index():
    repos = []
    for name in os.listdir(app.config['REPOS_ROOT']):
        if repo_exists(name):
            repos.append(name)
    return render_template('repo_list.html', repos=repos)

@app.route('/create', methods=['POST'])
def create_repo():
    name = request.form.get('name', '').strip()
    if not name:
        flash('Repository name is required', 'error')
        return redirect(url_for('index'))
    root = get_repo_root(name)
    if os.path.exists(root):
        flash('Repository already exists', 'error')
        return redirect(url_for('index'))
    os.makedirs(root, exist_ok=True)
    ugit.init_repo(git_dir=os.path.join(root, '.ugit'))
    flash(f'Created repository: {name}', 'success')
    return redirect(url_for('repo_summary', repo_name=name))

@app.route('/<repo_name>/')
def repo_summary(repo_name):
    repo_root = get_repo_or_404(repo_name)
    git_dir = os.path.join(repo_root, '.ugit')
    branch, head_sha = ugit.get_head(git_dir=git_dir)
    commits = []
    if head_sha:
        for sha, lines, parents in ugit.iter_commits(repo_root, head_sha, 20):
            commits.append(ugit.build_commit_info(sha, lines, parents))
    branches = ugit.list_branches(git_dir=git_dir)
    tags = ugit.list_tags(git_dir=git_dir)
    return render_template('repo.html',
                           repo_name=repo_name,
                           commit=commits[0] if commits else None,
                           commits=commits,
                           branches=branches,
                           tags=tags,
                           current_branch=branch)

@app.route('/<repo_name>/commits/<path:ref_or_sha>')
def commits_list(repo_name, ref_or_sha):
    repo_root = get_repo_or_404(repo_name)
    try:
        sha = ugit.resolve_ref(repo_root, ref_or_sha)
    except ValueError:
        abort(404)
    commit_list = []
    for s, lines, parents in ugit.iter_commits(repo_root, sha, 50):
        commit_list.append(ugit.build_commit_info(s, lines, parents))
    return render_template('commits.html',
                           repo_name=repo_name,
                           ref_or_sha=ref_or_sha,
                           commits=commit_list)

@app.route('/<repo_name>/commit/<path:sha>')
def commit_view(repo_name, sha):
    repo_root = get_repo_or_404(repo_name)
    try:
        full_sha = ugit.resolve_ref(repo_root, sha)
    except ValueError:
        abort(404)
    git_dir = os.path.join(repo_root, '.ugit')
    typ, data = ugit.read_raw_object(full_sha, git_dir)
    if typ != 'commit':
        abort(404)
    lines = data.decode('utf-8').split('\n')
    parents = [l.split()[1] for l in lines if l.startswith('parent ')]
    commit_info = ugit.build_commit_info(full_sha, lines, parents)

    # diff
    tree_sha = lines[0].split()[1]
    current_tree = ugit.parse_tree(tree_sha, git_dir)
    parent_sha = parents[0] if parents else None
    parent_tree = {}
    if parent_sha:
        parent_tree = ugit.get_commit_tree(parent_sha, git_dir)
    diffs = []
    all_files = set(list(parent_tree.keys()) + list(current_tree.keys()))
    for fname in sorted(all_files):
        old = parent_tree.get(fname)
        new = current_tree.get(fname)
        change_type = 'M'
        if old is None:
            change_type = 'A'
        elif new is None:
            change_type = 'D'
        old_content = ugit.read_blob(old, git_dir) if old else b''
        new_content = ugit.read_blob(new, git_dir) if new else b''
        diff_text = generate_diff_text(old_content, new_content, fname)
        is_binary = (diff_text == 'Binary files differ')
        diffs.append({
            'change_type': change_type,
            'a_path': fname,
            'b_path': fname,
            'lines': parse_diff_to_side_by_side(diff_text),
            'is_binary': is_binary
        })

    is_head = (full_sha == ugit.get_head(git_dir)[1])
    return render_template('commit.html',
                           repo_name=repo_name,
                           commit=commit_info,
                           diffs=diffs,
                           is_head=is_head,
                           parent_sha=parent_sha)

@app.route('/<repo_name>/tree/<path:ref_or_sha>/')
@app.route('/<repo_name>/tree/<path:ref_or_sha>/<path:path>')
def tree_view(repo_name, ref_or_sha, path=''):
    repo_root = get_repo_or_404(repo_name)
    try:
        sha = ugit.resolve_ref(repo_root, ref_or_sha)
    except ValueError:
        abort(404)
    git_dir = os.path.join(repo_root, '.ugit')
    tree = ugit.get_commit_tree(sha, git_dir)
    if path:
        if path in tree:
            return redirect(url_for('blob_view', repo_name=repo_name, ref_or_sha=ref_or_sha, path=path))
        abort(404)
    items = [{'name': name, 'type': 'blob', 'path': name} for name in tree]
    items.sort(key=lambda x: x['name'].lower())
    return render_template('tree.html',
                           repo_name=repo_name,
                           ref=ref_or_sha,
                           path=path,
                           items=items,
                           commit={'hexsha': sha})

@app.route('/<repo_name>/blob/<path:ref_or_sha>/<path:path>')
def blob_view(repo_name, ref_or_sha, path):
    repo_root = get_repo_or_404(repo_name)
    try:
        sha = ugit.resolve_ref(repo_root, ref_or_sha)
    except ValueError:
        abort(404)
    git_dir = os.path.join(repo_root, '.ugit')
    tree = ugit.get_commit_tree(sha, git_dir)
    if path not in tree:
        abort(404)
    raw = ugit.read_blob(tree[path], git_dir)
    try:
        content = raw.decode('utf-8', errors='replace')
        is_binary = '\0' in content
    except UnicodeDecodeError:
        content = raw.decode('latin-1', errors='replace')
        is_binary = True
    return render_template('blob.html',
                           repo_name=repo_name,
                           ref=ref_or_sha,
                           path=path,
                           content=content,
                           is_binary=is_binary,
                           size=len(raw),
                           commit_sha=sha)

@app.route('/<repo_name>/download/<path:ref_or_sha>/<path:path>')
def download_blob(repo_name, ref_or_sha, path):
    repo_root = get_repo_or_404(repo_name)
    try:
        sha = ugit.resolve_ref(repo_root, ref_or_sha)
    except ValueError:
        abort(404)
    git_dir = os.path.join(repo_root, '.ugit')
    tree = ugit.get_commit_tree(sha, git_dir)
    if path not in tree:
        abort(404)
    raw = ugit.read_blob(tree[path], git_dir)
    filename = path.split('/')[-1]
    return Response(raw, mimetype='application/octet-stream',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"'})

@app.route('/<repo_name>/diff/<ref_a>..<ref_b>')
def diff_view(repo_name, ref_a, ref_b):
    repo_root = get_repo_or_404(repo_name)
    try:
        sha_a = ugit.resolve_ref(repo_root, ref_a)
        sha_b = ugit.resolve_ref(repo_root, ref_b)
    except ValueError:
        abort(404)
    git_dir = os.path.join(repo_root, '.ugit')
    tree_a = ugit.get_commit_tree(sha_a, git_dir)
    tree_b = ugit.get_commit_tree(sha_b, git_dir)
    all_files = set(list(tree_a.keys()) + list(tree_b.keys()))
    diffs = []
    for fname in sorted(all_files):
        old = tree_a.get(fname)
        new = tree_b.get(fname)
        change_type = 'M'
        if old is None: change_type = 'A'
        elif new is None: change_type = 'D'
        old_content = ugit.read_blob(old, git_dir) if old else b''
        new_content = ugit.read_blob(new, git_dir) if new else b''
        diffs.append({
            'change_type': change_type,
            'a_path': fname,
            'b_path': fname,
            'diff': generate_diff_text(old_content, new_content, fname)
        })
    return render_template('diff.html',
                           repo_name=repo_name,
                           ref_a=ref_a,
                           ref_b=ref_b,
                           diffs=diffs)

@app.route('/<repo_name>/branch', methods=['GET', 'POST'])
def branch_manage(repo_name):
    repo_root = get_repo_or_404(repo_name)
    git_dir = os.path.join(repo_root, '.ugit')
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        start = request.form.get('start', 'HEAD').strip()
        if not name:
            flash('Branch name required', 'error')
            return redirect(url_for('repo_summary', repo_name=repo_name))
        try:
            start_sha = ugit.resolve_ref(repo_root, start)
        except ValueError:
            flash(f'Invalid start point: {start}', 'error')
            return redirect(url_for('repo_summary', repo_name=repo_name))
        ugit.set_ref(f'refs/heads/{name}', start_sha, git_dir)
        flash(f'Branch {name} created at {start_sha[:7]}', 'success')
        return redirect(url_for('repo_summary', repo_name=repo_name))
    return redirect(url_for('repo_summary', repo_name=repo_name))

@app.route('/<repo_name>/tag', methods=['GET', 'POST'])
def tag_manage(repo_name):
    repo_root = get_repo_or_404(repo_name)
    git_dir = os.path.join(repo_root, '.ugit')
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('Tag name required', 'error')
            return redirect(url_for('repo_summary', repo_name=repo_name))
        _, head_sha = ugit.get_head(git_dir)
        if not head_sha:
            flash('No commits to tag', 'error')
            return redirect(url_for('repo_summary', repo_name=repo_name))
        ugit.set_ref(f'refs/tags/{name}', head_sha, git_dir)
        flash(f'Tag {name} created at {head_sha[:7]}', 'success')
        return redirect(url_for('repo_summary', repo_name=repo_name))
    return redirect(url_for('repo_summary', repo_name=repo_name))

@app.route('/<repo_name>/gc', methods=['POST'])
def gc_repo(repo_name):
    repo_root = get_repo_or_404(repo_name)
    git_dir = os.path.join(repo_root, '.ugit')
    try:
        ugit.cmd_gc(git_dir=git_dir)
        flash('Garbage collection completed', 'success')
    except Exception as e:
        flash(f'GC failed: {str(e)}', 'error')
    return redirect(url_for('repo_summary', repo_name=repo_name))

@app.route('/<repo_name>/checkout', methods=['POST'])
def checkout_repo(repo_name):
    repo_root = get_repo_or_404(repo_name)
    branch = request.form.get('branch', '').strip()
    if not branch:
        flash('Branch name required', 'error')
        return redirect(url_for('repo_summary', repo_name=repo_name))
    git_dir = os.path.join(repo_root, '.ugit')
    if not ugit.get_ref(f'refs/heads/{branch}', git_dir):
        flash(f'Branch {branch} does not exist', 'error')
        return redirect(url_for('repo_summary', repo_name=repo_name))
    ugit.set_head_ref(branch, git_dir)
    flash(f'Switched to branch {branch}', 'success')
    return redirect(url_for('repo_summary', repo_name=repo_name))

@app.route('/<repo_name>/merge', methods=['POST'])
def merge_repo(repo_name):
    repo_root = get_repo_or_404(repo_name)
    branch = request.form.get('branch', '').strip()
    if not branch:
        flash('Branch name required', 'error')
        return redirect(url_for('repo_summary', repo_name=repo_name))
    git_dir = os.path.join(repo_root, '.ugit')
    try:
        ugit.cmd_merge(branch, git_dir=git_dir)
        flash(f'Merged {branch} into current branch', 'success')
    except Exception as e:
        flash(f'Merge failed: {str(e)}', 'error')
    return redirect(url_for('repo_summary', repo_name=repo_name))

@app.route('/<repo_name>/status')
def status_view(repo_name):
    repo_root = get_repo_or_404(repo_name)
    git_dir = os.path.join(repo_root, '.ugit')
    branch, head_sha = ugit.get_head(git_dir)
    head_tree = ugit.get_commit_tree(head_sha, git_dir) if head_sha else {}
    index = ugit.read_index(git_dir)

    staged = []
    for f in set(list(head_tree.keys()) + list(index.keys())):
        in_head = f in head_tree
        in_index = f in index
        if in_head and not in_index:
            staged.append({'status': 'deleted', 'file': f})
        elif not in_head and in_index:
            staged.append({'status': 'new file', 'file': f})
        elif in_head and in_index:
            head_data = ugit.read_blob(head_tree[f], git_dir)
            idx_data = ugit.read_blob(index[f], git_dir)
            if head_data != idx_data:
                staged.append({'status': 'modified', 'file': f})

    unstaged = []
    for f, idx_sha in index.items():
        if not os.path.exists(f):
            unstaged.append({'status': 'deleted', 'file': f})
        else:
            with open(f, 'rb') as wf:
                wd_data = wf.read()
            idx_data = ugit.read_blob(idx_sha, git_dir)
            if wd_data != idx_data:
                unstaged.append({'status': 'modified', 'file': f})

    untracked = []
    for f in os.listdir(repo_root):
        full = os.path.join(repo_root, f)
        if os.path.isfile(full) and not f.startswith('.') and f not in index:
            untracked.append(f)

    # HTML base.html
    html = '''{% extends "base.html" %}
{% block title %}Status – {{ repo_name }}{% endblock %}
{% block content %}
<h3>Status for {{ repo_name }}</h3>
<p>On branch {{ branch }}{% if not branch %}detached at {{ head_sha[:7] }}{% endif %}</p>
<h4>Staged changes</h4>
{% if staged %}
<ul>
{% for item in staged %}
<li>{{ item.status }}: {{ item.file }}</li>
{% endfor %}
</ul>
{% else %}
<p>No staged changes.</p>
{% endif %}
<h4>Unstaged changes</h4>
{% if unstaged %}
<ul>
{% for item in unstaged %}
<li>{{ item.status }}: {{ item.file }}</li>
{% endfor %}
</ul>
{% else %}
<p>No unstaged changes.</p>
{% endif %}
<h4>Untracked files</h4>
{% if untracked %}
<ul>
{% for f in untracked %}
<li>{{ f }}</li>
{% endfor %}
</ul>
{% else %}
<p>No untracked files.</p>
{% endif %}
<a href="{{ url_for('repo_summary', repo_name=repo_name) }}" class="btn btn-secondary">Back</a>
{% endblock %}'''
    return render_template_string(html,
                                  repo_name=repo_name,
                                  branch=branch,
                                  head_sha=head_sha,
                                  staged=staged,
                                  unstaged=unstaged,
                                  untracked=untracked)

@app.route('/<repo_name>/diff_form', methods=['GET', 'POST'])
def diff_form(repo_name):
    if request.method == 'POST':
        ref_a = request.form.get('ref_a', '').strip()
        ref_b = request.form.get('ref_b', '').strip()
        if ref_a and ref_b:
            return redirect(url_for('diff_view', repo_name=repo_name, ref_a=ref_a, ref_b=ref_b))
        flash('Both references are required', 'error')
    # простая форма
    html = '''{% extends "base.html" %}
{% block title %}Diff – {{ repo_name }}{% endblock %}
{% block content %}
<h3>Compare revisions</h3>
<form method="POST">
  <div class="mb-3">
    <label>Old revision</label>
    <input type="text" name="ref_a" class="form-control" required>
  </div>
  <div class="mb-3">
    <label>New revision</label>
    <input type="text" name="ref_b" class="form-control" required>
  </div>
  <button class="btn btn-primary">Compare</button>
</form>
{% endblock %}'''
    return render_template_string(html, repo_name=repo_name)

if __name__ == '__main__':
    app.run() #debug=False