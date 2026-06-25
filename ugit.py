import sys
import os
import hashlib
import zlib
import difflib
import struct

MODE_BLOB = '100644'

def init_repo(git_dir='.ugit'):
    objects_dir = os.path.join(git_dir, 'objects')
    heads_dir = os.path.join(git_dir, 'refs', 'heads')
    tags_dir = os.path.join(git_dir, 'refs', 'tags')
    os.makedirs(objects_dir, exist_ok=True)
    os.makedirs(heads_dir, exist_ok=True)
    os.makedirs(tags_dir, exist_ok=True)
    with open(os.path.join(git_dir, 'HEAD'), 'w') as f:
        f.write('ref: refs/heads/master')
    open(os.path.join(git_dir, 'index'), 'w').close()
    print(f'Инициализирован пустой ugit репозиторий в {git_dir}/')

def hash_object(data: bytes, obj_type: str, git_dir='.ugit') -> str:
    header = f'{obj_type} {len(data)}\0'.encode()
    store = header + data
    sha1 = hashlib.sha1(store).hexdigest()
    obj_path = os.path.join(git_dir, 'objects', sha1[:2], sha1[2:])
    os.makedirs(os.path.dirname(obj_path), exist_ok=True)
    with open(obj_path, 'wb') as f:
        f.write(zlib.compress(store))
    return sha1

def decode_varint(f) -> int:
    value = 0
    shift = 0
    while True:
        b = f.read(1)
        if not b:
            raise ValueError("Неожиданный конец файла")
        byte = b[0]
        value |= (byte & 0x7f) << shift
        if not (byte & 0x80):
            break
        shift += 7
    return value

def encode_varint(value: int) -> bytes:
    result = bytearray()
    while value > 0x7f:
        result.append((value & 0x7f) | 0x80)
        value >>= 7
    result.append(value & 0x7f)
    return bytes(result)

def read_raw_object(sha1: str, git_dir='.ugit') -> tuple[str, bytes]:
    # loose
    path = os.path.join(git_dir, 'objects', sha1[:2], sha1[2:])
    if os.path.exists(path):
        with open(path, 'rb') as f:
            raw = zlib.decompress(f.read())
        null_pos = raw.index(b'\0')
        header = raw[:null_pos].decode()
        obj_type, size_str = header.split()
        data = raw[null_pos + 1:]
        assert int(size_str) == len(data), f'Несовпадение размера объекта {sha1}'
        return obj_type, data
    # pack
    pack_dir = os.path.join(git_dir, 'objects', 'pack')
    if os.path.isdir(pack_dir):
        for entry in os.listdir(pack_dir):
            if entry.endswith('.packidx'):
                idx_path = os.path.join(pack_dir, entry)
                with open(idx_path, 'r') as f:
                    for line in f:
                        idx_sha, offset = line.strip().split()
                        if idx_sha == sha1:
                            return read_pack_object(os.path.join(pack_dir, entry[:-8] + '.pack'), int(offset), git_dir)
    raise FileNotFoundError(f'Объект {sha1} не найден')

def read_pack_object(pack_path: str, offset: int, git_dir='.ugit') -> tuple[str, bytes]:
    with open(pack_path, 'rb') as f:
        f.seek(offset)
        first_byte = f.read(1)[0]
        obj_type = (first_byte >> 4) & 7   # 1=commit, 2=tree, 3=blob, 7=REF_DELTA
        size_low = first_byte & 0x0f
        if size_low == 15:
            size = decode_varint(f)
        else:
            size = size_low
        base_sha = None
        if obj_type == 7:   
            base_sha = f.read(20).hex()
        decompressor = zlib.decompressobj()
        data_chunks = []
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            try:
                data_chunks.append(decompressor.decompress(chunk))
            except zlib.error:
                break
            if decompressor.eof:
                break
        payload = b''.join(data_chunks)
        if obj_type == 7:
            base_type, base_data = read_raw_object(base_sha, git_dir)
            if base_type != 'blob':
                raise ValueError(f"Базовый объект дельты не blob: {base_sha}")
            old_lines = base_data.decode('utf-8').splitlines(keepends=True)
            new_lines = apply_unified_diff(old_lines, payload.decode('utf-8'))
            return 'blob', ''.join(new_lines).encode('utf-8')
        type_map = {1: 'commit', 2: 'tree', 3: 'blob'}
        return type_map.get(obj_type, 'unknown'), payload

def read_blob(sha1: str, git_dir='.ugit') -> bytes:
    typ, data = read_raw_object(sha1, git_dir)
    if typ != 'blob':
        raise ValueError(f'Ожидался blob, получен {typ}')
    return data

def read_index(git_dir='.ugit') -> dict:
    index_path = os.path.join(git_dir, 'index')
    index = {}
    if os.path.exists(index_path):
        with open(index_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    sha1, name = line.split(' ', 1)
                    index[name] = sha1
    return index

def write_index(index: dict, git_dir='.ugit'):
    with open(os.path.join(git_dir, 'index'), 'w') as f:
        for name, sha1 in sorted(index.items()):
            f.write(f'{sha1} {name}\n')

def get_ref(ref_path: str, git_dir='.ugit') -> str | None:
    full = os.path.join(git_dir, ref_path)
    if os.path.isfile(full):
        with open(full) as f:
            return f.read().strip()
    # packed-refs
    packed_path = os.path.join(git_dir, 'packed-refs')
    if os.path.exists(packed_path):
        with open(packed_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                sha, name = line.split(' ', 1)
                if name == ref_path:
                    return sha
    return None

def set_ref(ref_path: str, sha1: str, git_dir='.ugit'):
    full = os.path.join(git_dir, ref_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, 'w') as f:
        f.write(sha1)

def get_head(git_dir='.ugit') -> tuple:
    with open(os.path.join(git_dir, 'HEAD')) as f:
        head = f.read().strip()
    if head.startswith('ref: '):
        ref = head[5:]
        branch = ref.split('/')[-1]
        return branch, get_ref(ref, git_dir)
    else:
        return None, head

def set_head_ref(branch: str, git_dir='.ugit'):
    with open(os.path.join(git_dir, 'HEAD'), 'w') as f:
        f.write(f'ref: refs/heads/{branch}')

def create_tree(index: dict, git_dir='.ugit') -> str:
    entries = []
    for name, sha1 in sorted(index.items()):
        entry = f'{MODE_BLOB} {name}\0'.encode() + bytes.fromhex(sha1)
        entries.append(entry)
    return hash_object(b''.join(entries), 'tree', git_dir)

def parse_tree(tree_sha1: str, git_dir='.ugit') -> dict:
    _, data = read_raw_object(tree_sha1, git_dir)
    result = {}
    pos = 0
    while pos < len(data):
        null_pos = data.index(b'\0', pos)
        header = data[pos:null_pos].decode()
        mode, name = header.split(' ', 1)
        sha1_bytes = data[null_pos + 1:null_pos + 21]
        result[name] = sha1_bytes.hex()
        pos = null_pos + 21
    return result

def get_commit_tree(commit_sha: str, git_dir='.ugit') -> dict:
    _, data = read_raw_object(commit_sha, git_dir)
    tree_sha = data.decode('utf-8').split('\n')[0].split()[1]
    return parse_tree(tree_sha, git_dir)

def get_commit_parents(commit_sha: str, git_dir='.ugit') -> list:
    _, data = read_raw_object(commit_sha, git_dir)
    parents = []
    for line in data.decode('utf-8').split('\n'):
        if line.startswith('parent '):
            parents.append(line.split()[1])
    return parents

def create_commit(tree_sha: str, parents: list, message: str, git_dir='.ugit') -> str:
    parent_lines = ''.join(f'parent {p}\n' for p in parents)
    content = f'tree {tree_sha}\n{parent_lines}author ugit <>\ncommitter ugit <>\n\n{message}\n'.encode()
    return hash_object(content, 'commit', git_dir)

def apply_unified_diff(original_lines: list, diff_text: str) -> list:
    if not diff_text:
        return original_lines[:]
    diff_lines = diff_text.split('\n')
    result = []
    orig_idx = 0
    line_no = 0
    while line_no < len(diff_lines):
        line = diff_lines[line_no]
        if line.startswith('@@'):
            parts = line.split()
            old_info = parts[1]
            old_start = int(old_info.split(',')[0][1:]) - 1
            while orig_idx < old_start:
                if orig_idx >= len(original_lines):
                    raise ValueError('Патч не соответствует оригиналу')
                result.append(original_lines[orig_idx])
                orig_idx += 1
            line_no += 1
            while line_no < len(diff_lines) and not diff_lines[line_no].startswith('@@'):
                hunk_line = diff_lines[line_no]
                if hunk_line.startswith(' '):
                    if orig_idx >= len(original_lines) or original_lines[orig_idx] != hunk_line[1:]:
                        raise ValueError('Контекст патча не совпадает')
                    result.append(original_lines[orig_idx])
                    orig_idx += 1
                elif hunk_line.startswith('-'):
                    if orig_idx >= len(original_lines) or original_lines[orig_idx] != hunk_line[1:]:
                        raise ValueError('Удаляемая строка не совпадает')
                    orig_idx += 1
                elif hunk_line.startswith('+'):
                    result.append(hunk_line[1:])
                line_no += 1
        else:
            line_no += 1
    while orig_idx < len(original_lines):
        result.append(original_lines[orig_idx])
        orig_idx += 1
    return result

def resolve_ref(repo_root: str, ref_name: str) -> str:
    git_dir = os.path.join(repo_root, '.ugit')
    # ветки
    heads_dir = os.path.join(git_dir, 'refs', 'heads')
    if os.path.isdir(heads_dir) and ref_name in os.listdir(heads_dir):
        return get_ref(f'refs/heads/{ref_name}', git_dir)
    # теги
    tags_dir = os.path.join(git_dir, 'refs', 'tags')
    if os.path.isdir(tags_dir) and ref_name in os.listdir(tags_dir):
        return get_ref(f'refs/tags/{ref_name}', git_dir)
    # прямой SHA
    try:
        read_raw_object(ref_name, git_dir)
        return ref_name
    except:
        # поиск по префиксу в loose
        objects_dir = os.path.join(git_dir, 'objects')
        for root, dirs, files in os.walk(objects_dir):
            for f in files:
                full = os.path.basename(root) + f
                if full.startswith(ref_name):
                    try:
                        typ, _ = read_raw_object(full, git_dir)
                        if typ == 'commit':
                            return full
                    except:
                        pass
        # поиск в pack
        pack_dir = os.path.join(objects_dir, 'pack')
        if os.path.isdir(pack_dir):
            for idx_file in os.listdir(pack_dir):
                if idx_file.endswith('.packidx'):
                    with open(os.path.join(pack_dir, idx_file)) as f:
                        for line in f:
                            sha, offset = line.strip().split()
                            if sha.startswith(ref_name):
                                return sha
    raise ValueError(f'Ссылка {ref_name} не найдена')

def iter_commits(repo_root: str, start_sha: str, max_count=50):
    git_dir = os.path.join(repo_root, '.ugit')
    sha = start_sha
    count = 0
    while sha and count < max_count:
        try:
            typ, data = read_raw_object(sha, git_dir)
            if typ != 'commit':
                break
            count += 1
            lines = data.decode('utf-8').split('\n')
            parents = [l.split()[1] for l in lines if l.startswith('parent ')]
            yield sha, lines, parents
            sha = parents[0] if parents else None
        except:
            break

def build_commit_info(sha: str, lines: list, parents: list) -> dict:
    empty = lines.index('') if '' in lines else len(lines)
    msg = '\n'.join(lines[empty+1:]).strip()
    author = 'unknown'
    date = 0
    for line in lines:
        if line.startswith('author '):
            parts = line.split()
            try:
                date = int(parts[-2])
                author = ' '.join(parts[1:-2]) + ' ' + parts[-1]
            except:
                pass
    return {
        'sha': sha,
        'short_sha': sha[:7],
        'message': msg,
        'author': author,
        'date': date,
        'parents': parents
    }

# cli
def cmd_add(files: list, git_dir='.ugit'):
    index = read_index(git_dir)
    for fname in files:
        if not os.path.exists(fname):
            print(f'Ошибка: файл {fname} не существует')
            continue
        with open(fname, 'rb') as f:
            data = f.read()
        blob_sha = hash_object(data, 'blob', git_dir)
        index[fname] = blob_sha
        print(f'Добавлен {fname} ({blob_sha[:7]})')
    write_index(index, git_dir)

def cmd_commit(message: str, git_dir='.ugit'):
    index = read_index(git_dir)
    if not index:
        print('Нечего коммитить (индекс пуст)')
        return
    tree_sha = create_tree(index, git_dir)
    branch, parent_sha = get_head(git_dir)
    parents = [parent_sha] if parent_sha else []
    commit_sha = create_commit(tree_sha, parents, message, git_dir)
    if branch:
        set_ref(f'refs/heads/{branch}', commit_sha, git_dir)
        print(f'[{branch} {commit_sha[:7]}] {message}')
    else:
        with open(os.path.join(git_dir, 'HEAD'), 'w') as f:
            f.write(commit_sha)
        print(f'[detached {commit_sha[:7]}] {message}')

def cmd_log(git_dir='.ugit'):
    _, sha = get_head(git_dir)
    if not sha:
        print('Нет коммитов')
        return
    while sha:
        _, data = read_raw_object(sha, git_dir)
        lines = data.decode('utf-8').split('\n')
        parents = [l.split()[1] for l in lines if l.startswith('parent ')]
        empty = lines.index('') if '' in lines else len(lines)
        msg = '\n'.join(lines[empty+1:]).strip()
        print(f'commit {sha}')
        if parents:
            print(f'Parents: {" ".join(p[:7] for p in parents)}')
        print(f'    {msg}\n')
        sha = parents[0] if parents else None

def cmd_checkout(target: str, git_dir='.ugit'):
    branch, cur_sha = get_head(git_dir)
    heads_dir = os.path.join(git_dir, 'refs', 'heads')
    tags_dir = os.path.join(git_dir, 'refs', 'tags')
    repo_root = os.path.abspath(os.path.join(git_dir, '..'))
    
    # ветки
    if os.path.isdir(heads_dir) and target in os.listdir(heads_dir):
        new_sha = get_ref(f'refs/heads/{target}', git_dir)
        set_head_ref(target, git_dir)
        print(f'Переключено на ветку {target}')
    # теги
    elif os.path.isdir(tags_dir) and target in os.listdir(tags_dir):
        new_sha = get_ref(f'refs/tags/{target}', git_dir)
        with open(os.path.join(git_dir, 'HEAD'), 'w') as f:
            f.write(new_sha)
        print(f'Переключено на тег {target} (detached HEAD)')
    else:
        try:
            new_sha = resolve_ref(repo_root, target)
        except ValueError:
            print(f'Ошибка: {target} не является веткой, тегом или коммитом')
            return
        with open(os.path.join(git_dir, 'HEAD'), 'w') as f:
            f.write(new_sha)
        print(f'Переключено на коммит {new_sha[:7]} (detached HEAD)')

    # восстанавливение из коммита
    tree = get_commit_tree(new_sha, git_dir)
    new_index = {}
    for fname, blob_sha in tree.items():
        content = read_blob(blob_sha, git_dir)
        with open(fname, 'wb') as f:
            f.write(content)
        new_index[fname] = blob_sha
        print(f'Восстановлен {fname}')
    # удаление файло вне дерева
    for f in os.listdir('.'):
        if os.path.isfile(f) and f not in tree and not f.startswith('.'):
            os.remove(f)
            print(f'Удалён {f}')
    write_index(new_index, git_dir)

def list_branches(git_dir='.ugit') -> list:
    """Возвращает список имён веток (без refs/heads/) из loose и packed-refs."""
    branches = set()
    heads_dir = os.path.join(git_dir, 'refs', 'heads')
    if os.path.isdir(heads_dir):
        for name in os.listdir(heads_dir):
            if os.path.isfile(os.path.join(heads_dir, name)):
                branches.add(name)
    packed_path = os.path.join(git_dir, 'packed-refs')
    if os.path.exists(packed_path):
        with open(packed_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                sha, ref = line.split(' ', 1)
                if ref.startswith('refs/heads/'):
                    branches.add(ref[11:])  
    return sorted(branches)

def list_tags(git_dir='.ugit') -> list:
    """Возвращает список имён тегов (без refs/tags/) из loose и packed-refs."""
    tags = set()
    tags_dir = os.path.join(git_dir, 'refs', 'tags')
    if os.path.isdir(tags_dir):
        for name in os.listdir(tags_dir):
            if os.path.isfile(os.path.join(tags_dir, name)):
                tags.add(name)
    packed_path = os.path.join(git_dir, 'packed-refs')
    if os.path.exists(packed_path):
        with open(packed_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                sha, ref = line.split(' ', 1)
                if ref.startswith('refs/tags/'):
                    tags.add(ref[10:])   
    return sorted(tags)

def cmd_branch(args: list, git_dir='.ugit'):
    if not args:
        current, _ = get_head(git_dir)
        for b in list_branches(git_dir):
            marker = '*' if b == current else ' '
            print(f'{marker} {b}')
    else:
        name = args[0]
        if len(args) > 1:
            start = args[1]
            # start
            try:
                start_sha = resolve_ref(os.path.dirname(git_dir), start)
            except:
                print(f'Не удалось разрешить {start}')
                return
        else:
            _, start_sha = get_head(git_dir)
        if not start_sha:
            print('Нет коммитов для создания ветки')
            return
        set_ref(f'refs/heads/{name}', start_sha, git_dir)
        print(f'Ветка {name} создана на {start_sha[:7]}')

def cmd_status(git_dir='.ugit'):
    branch, head_sha = get_head(git_dir)
    if branch:
        print(f'На ветке {branch}')
    else:
        print(f'HEAD отделён на {head_sha[:7] if head_sha else "???"}')
    head_tree = get_commit_tree(head_sha, git_dir) if head_sha else {}
    index = read_index(git_dir)

    staged = []
    for f in set(list(head_tree.keys()) + list(index.keys())):
        in_head = f in head_tree
        in_index = f in index
        if in_head and not in_index:
            staged.append(f'  удалён:  {f}')
        elif not in_head and in_index:
            staged.append(f'  новый файл: {f}')
        elif in_head and in_index:
            head_data = read_blob(head_tree[f], git_dir)
            idx_data = read_blob(index[f], git_dir)
            if head_data != idx_data:
                staged.append(f'  изменён: {f}')
    if staged:
        print('\nИзменения, которые будут закоммичены:')
        for s in staged:
            print(s)
    else:
        print('  (нет индексированных изменений)')

    unstaged = []
    for f, idx_sha in index.items():
        if not os.path.exists(f):
            unstaged.append(f'  удалён:  {f}')
        else:
            with open(f, 'rb') as wf:
                wd_data = wf.read()
            idx_data = read_blob(idx_sha, git_dir)
            if wd_data != idx_data:
                unstaged.append(f'  изменён: {f}')
    for f in os.listdir('.'):
        if not os.path.isfile(f) or f.startswith('.') or f in index:
            continue
        unstaged.append(f'  неотслеживаемый: {f}')
    if unstaged:
        print('\nНеиндексированные изменения / неотслеживаемые файлы:')
        for s in unstaged:
            print(s)

def cmd_diff(args: list, git_dir='.ugit'):
    if not args:
        index = read_index(git_dir)
        for f, sha in index.items():
            if not os.path.exists(f):
                print(f'Файл {f} был удалён')
                continue
            with open(f, 'rb') as wf:
                wd = wf.read()
            idx_data = read_blob(sha, git_dir)
            if wd != idx_data:
                print(f'\n--- {f} (index)')
                print(f'+++ {f} (working)')
                sys.stdout.writelines(
                    difflib.unified_diff(
                        idx_data.decode('utf-8').splitlines(keepends=True),
                        wd.decode('utf-8').splitlines(keepends=True),
                        fromfile=f'{f} (index)', tofile=f'{f} (working)', lineterm=''))
    elif args[0] == '--staged':
        _, head_sha = get_head(git_dir)
        if not head_sha:
            print('Нет HEAD')
            return
        head_tree = get_commit_tree(head_sha, git_dir)
        index = read_index(git_dir)
        for f in set(list(head_tree.keys()) + list(index.keys())):
            old = read_blob(head_tree[f], git_dir) if f in head_tree else b''
            new = read_blob(index[f], git_dir) if f in index else b''
            if old != new:
                print(f'\n--- {f} (HEAD)')
                print(f'+++ {f} (staged)')
                sys.stdout.writelines(
                    difflib.unified_diff(
                        old.decode('utf-8').splitlines(keepends=True),
                        new.decode('utf-8').splitlines(keepends=True),
                        fromfile=f'{f} (HEAD)', tofile=f'{f} (staged)', lineterm=''))
    elif len(args) == 1:
        commit = args[0]
        tree = get_commit_tree(commit, git_dir)
        for f in set(list(tree.keys())):
            old = read_blob(tree[f], git_dir) if f in tree else b''
            if os.path.exists(f):
                with open(f, 'rb') as wf:
                    new = wf.read()
            else:
                new = b''
            if old != new:
                print(f'\n--- {f} ({commit[:7]})')
                print(f'+++ {f} (working)')
                try:
                    old_lines = old.decode('utf-8').splitlines(keepends=True)
                    new_lines = new.decode('utf-8').splitlines(keepends=True)
                except:
                    print('(бинарный файл)')
                    continue
                sys.stdout.writelines(
                    difflib.unified_diff(old_lines, new_lines, fromfile=f'{f} (old)', tofile=f'{f} (new)', lineterm=''))
    elif len(args) == 2:
        tree1 = get_commit_tree(args[0], git_dir)
        tree2 = get_commit_tree(args[1], git_dir)
        all_files = set(list(tree1.keys()) + list(tree2.keys()))
        for f in all_files:
            data1 = read_blob(tree1[f], git_dir) if f in tree1 else b''
            data2 = read_blob(tree2[f], git_dir) if f in tree2 else b''
            if data1 != data2:
                print(f'\n--- {f} ({args[0][:7]})')
                print(f'+++ {f} ({args[1][:7]})')
                try:
                    t1 = data1.decode('utf-8').splitlines(keepends=True)
                    t2 = data2.decode('utf-8').splitlines(keepends=True)
                except:
                    print('(бинарный файл)')
                    continue
                sys.stdout.writelines(
                    difflib.unified_diff(t1, t2, fromfile=f'{f} (old)', tofile=f'{f} (new)', lineterm=''))

def find_merge_base(sha1_a: str, sha1_b: str, git_dir='.ugit') -> str | None:
    ancestors_a = set()
    queue = [sha1_a]
    while queue:
        cur = queue.pop()
        if cur in ancestors_a:
            continue
        ancestors_a.add(cur)
        for p in get_commit_parents(cur, git_dir):
            queue.append(p)
    queue = [sha1_b]
    while queue:
        cur = queue.pop(0)
        if cur in ancestors_a:
            return cur
        for p in get_commit_parents(cur, git_dir):
            queue.append(p)
    return None

def write_conflict(filename: str, our: bytes, their: bytes) -> bytes:
    our_str = our.decode('utf-8', errors='replace') if our else ''
    their_str = their.decode('utf-8', errors='replace') if their else ''
    merged = f'<<<<<<< HEAD\n{our_str}=======\n{their_str}>>>>>>> merged\n'
    return merged.encode('utf-8')

def cmd_merge(branch: str, git_dir='.ugit'):
    cur_branch, our_sha = get_head(git_dir)
    if not cur_branch:
        print('HEAD не указывает на ветку (detached)')
        return
    their_sha = get_ref(f'refs/heads/{branch}', git_dir)
    if not their_sha:
        print(f'Ветка {branch} не существует')
        return
    base_sha = find_merge_base(our_sha, their_sha, git_dir)
    if not base_sha:
        print('Не удалось найти общего предка')
        return
    if base_sha == their_sha:
        print('Уже обновлено')
        return
    if base_sha == our_sha:
        # ff
        set_ref(f'refs/heads/{cur_branch}', their_sha, git_dir)
        # обновление рабочей директории
        tree = get_commit_tree(their_sha, git_dir)
        new_index = {}
        for fname, blob_sha in tree.items():
            with open(fname, 'wb') as f:
                f.write(read_blob(blob_sha, git_dir))
            new_index[fname] = blob_sha
        write_index(new_index, git_dir)
        print(f'Fast-forward до {their_sha[:7]}')
        return

    base_tree = get_commit_tree(base_sha, git_dir)
    our_tree = get_commit_tree(our_sha, git_dir)
    their_tree = get_commit_tree(their_sha, git_dir)

    merged_index = {}
    conflicts = False
    all_files = set(list(base_tree.keys()) + list(our_tree.keys()) + list(their_tree.keys()))
    for f in all_files:
        base_data = read_blob(base_tree[f], git_dir) if f in base_tree else None
        our_data = read_blob(our_tree[f], git_dir) if f in our_tree else None
        their_data = read_blob(their_tree[f], git_dir) if f in their_tree else None

        if our_data == their_data:
            merged = our_data
        elif base_data == our_data:
            merged = their_data
        elif base_data == their_data:
            merged = our_data
        else:
            if base_data is None or our_data is None or their_data is None:
                merged = write_conflict(f, our_data, their_data)
                conflicts = True
            else:
                try:
                    base_lines = base_data.decode('utf-8').splitlines(keepends=True)
                    their_lines = their_data.decode('utf-8').splitlines(keepends=True)
                    diff_their = '\n'.join(difflib.unified_diff(base_lines, their_lines, lineterm=''))
                    our_lines = our_data.decode('utf-8').splitlines(keepends=True)
                    merged_lines = apply_unified_diff(our_lines, diff_their)
                    merged = ''.join(merged_lines).encode('utf-8')
                except:
                    merged = write_conflict(f, our_data, their_data)
                    conflicts = True

        if merged is not None:
            with open(f, 'wb') as wf:
                wf.write(merged)
            blob_sha = hash_object(merged, 'blob', git_dir)
            merged_index[f] = blob_sha

    write_index(merged_index, git_dir)
    if not conflicts:
        merge_msg = f"Merge branch '{branch}' into {cur_branch}"
        tree_sha = create_tree(merged_index, git_dir)
        merge_commit = create_commit(tree_sha, [our_sha, their_sha], merge_msg, git_dir)
        set_ref(f'refs/heads/{cur_branch}', merge_commit, git_dir)
        print(f'Слияние завершено. Коммит {merge_commit[:7]}')
    else:
        print('Возникли конфликты. Разрешите их, выполните add и commit.')

def cmd_tag(args: list, git_dir='.ugit'):
    if not args:
        tags = list_tags(git_dir)
        if tags:
            for t in tags:
                print(t)
        else:
            print('(нет тегов)')
    else:
        name = args[0]
        _, sha = get_head(git_dir)
        if not sha:
            print('Нет коммита для тега')
            return
        set_ref(f'refs/tags/{name}', sha, git_dir)
        print(f'Тег {name} создан на {sha[:7]}')

def cmd_gc(git_dir='.ugit'):
    print("Сборка мусора...")
    def collect_reachable(git_dir):
        reachable = set()
        refs_to_check = []
        heads_dir = os.path.join(git_dir, 'refs', 'heads')
        if os.path.isdir(heads_dir):
            for head in os.listdir(heads_dir):
                sha = get_ref(f'refs/heads/{head}', git_dir)
                if sha:
                    refs_to_check.append(sha)
        tags_dir = os.path.join(git_dir, 'refs', 'tags')
        if os.path.isdir(tags_dir):
            for tag in os.listdir(tags_dir):
                sha = get_ref(f'refs/tags/{tag}', git_dir)
                if sha:
                    refs_to_check.append(sha)
        with open(os.path.join(git_dir, 'HEAD')) as f:
            head_content = f.read().strip()
        if not head_content.startswith('ref: '):
            refs_to_check.append(head_content)
        while refs_to_check:
            sha = refs_to_check.pop()
            if sha in reachable:
                continue
            try:
                typ, data = read_raw_object(sha, git_dir)
            except FileNotFoundError:
                continue
            reachable.add(sha)
            if typ == 'commit':
                lines = data.decode('utf-8').split('\n')
                for line in lines:
                    if line.startswith('tree '):
                        tree_sha = line.split()[1]
                        refs_to_check.append(tree_sha)
                    elif line.startswith('parent '):
                        refs_to_check.append(line.split()[1])
            elif typ == 'tree':
                tree = parse_tree(sha, git_dir)
                for blob_sha in tree.values():
                    refs_to_check.append(blob_sha)
        return reachable

    reachable = collect_reachable(git_dir)
    print(f"Достижимых объектов: {len(reachable)}")

    commits = []
    trees = []
    blobs = []
    blob_contents = {}
    for sha in reachable:
        typ, data = read_raw_object(sha, git_dir)
        if typ == 'commit':
            commits.append(sha)
        elif typ == 'tree':
            trees.append(sha)
        elif typ == 'blob':
            blobs.append(sha)
            blob_contents[sha] = data

    # поиск дельта-кандидатов
    def find_delta_base(blob_shas, contents):
        base_for = {}
        for sha1 in blob_shas:
            content1 = contents[sha1]
            if b'\0' in content1:
                continue
            best_similarity = 0.5
            best_base = None
            for sha2 in blob_shas:
                if sha1 == sha2:
                    continue
                content2 = contents[sha2]
                if b'\0' in content2:
                    continue
                s = difflib.SequenceMatcher(None, content1.decode('utf-8'), content2.decode('utf-8')).ratio()
                if s > best_similarity:
                    best_similarity = s
                    best_base = sha2
            if best_base:
                base_for[sha1] = best_base
        return base_for

    delta_map = find_delta_base(blobs, blob_contents)

    pack_dir = os.path.join(git_dir, 'objects', 'pack')
    pack_name = f'pack-{hashlib.sha1(str(len(reachable)).encode()).hexdigest()[:8]}.pack'
    pack_path = os.path.join(pack_dir, pack_name)
    idx_path = pack_path.replace('.pack', '.packidx')
    os.makedirs(pack_dir, exist_ok=True)

    with open(pack_path, 'wb+') as pack:
        pack.write(b'PACK')
        pack.write(struct.pack('>I', 2))
        obj_count_pos = pack.tell()
        pack.write(struct.pack('>I', 0)) 
        idx_entries = []
        written = 0

        def write_object(sha, typ, data, base=None):
            nonlocal written
            offset = pack.tell()
            if typ == 'blob' and base:
                obj_type = 7  
                old_lines = blob_contents[base].decode('utf-8').splitlines(keepends=True)
                new_lines = data.decode('utf-8').splitlines(keepends=True)
                diff_text = '\n'.join(difflib.unified_diff(old_lines, new_lines, lineterm=''))
                payload = diff_text.encode('utf-8')
                size = len(payload)
            else:
                obj_type = {'commit':1, 'tree':2, 'blob':3}[typ]
                payload = data
                size = len(data)
            first_byte = (obj_type << 4) | (size & 0x0f)
            if size < 16:
                pack.write(bytes([first_byte]))
            else:
                pack.write(bytes([first_byte | 0x0f]))
                pack.write(encode_varint(size >> 4))
            if obj_type == 7:
                pack.write(bytes.fromhex(base))
            compressed = zlib.compress(payload)
            pack.write(compressed)
            idx_entries.append((sha, offset))
            written += 1

        # запись
        for sha in commits:
            _, data = read_raw_object(sha, git_dir)
            write_object(sha, 'commit', data)
        for sha in trees:
            _, data = read_raw_object(sha, git_dir)
            write_object(sha, 'tree', data)
        for sha in blobs:
            if sha in delta_map:
                continue
            write_object(sha, 'blob', blob_contents[sha])
        for sha in blobs:
            if sha not in delta_map:
                continue
            base = delta_map[sha]
            write_object(sha, 'blob', blob_contents[sha], base)
        pack.seek(obj_count_pos)
        pack.write(struct.pack('>I', written))
        pack.seek(0)
        total_data = pack.read()
        pack.seek(0, 2)
        pack.write(hashlib.sha1(total_data).digest())

    # индекс
    with open(idx_path, 'w') as idxf:
        for sha, offset in idx_entries:
            idxf.write(f'{sha} {offset}\n')

    objects_root = os.path.join(git_dir, 'objects')
    for root, dirs, files in os.walk(objects_root):
        if root == pack_dir:
            for f in files:
                if f != pack_name and f != os.path.basename(idx_path):
                    os.remove(os.path.join(root, f))
            continue
        for f in files:
            os.remove(os.path.join(root, f))
        for d in dirs:
            full = os.path.join(root, d)
            if not os.listdir(full):
                os.rmdir(full)

    packed = {}
    for d, ref_prefix in [(os.path.join(git_dir, 'refs', 'heads'), 'refs/heads/'),
                          (os.path.join(git_dir, 'refs', 'tags'), 'refs/tags/')]:
        if os.path.isdir(d):
            for name in os.listdir(d):
                full = os.path.join(d, name)
                if os.path.isfile(full):
                    with open(full) as f:
                        sha = f.read().strip()
                    packed[ref_prefix + name] = sha
                    os.remove(full)
    if packed:
        with open(os.path.join(git_dir, 'packed-refs'), 'w') as f:
            for ref, sha in sorted(packed.items()):
                f.write(f'{sha} {ref}\n')
    print("Сборка мусора завершена.")

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('ugit: команда не указана')
        print('Команды: init, add, commit, log, checkout, branch, status, diff, merge, tag, gc')
        sys.exit(1)

    cmd = sys.argv[1]
    args = sys.argv[2:]
    git_dir = '.ugit'  

    if cmd == 'init':
        init_repo(git_dir)
    elif cmd == 'add':
        cmd_add(args, git_dir)
    elif cmd == 'commit':
        if not args or args[0] != '-m' or len(args) < 2:
            print('Использование: commit -m "сообщение"')
        else:
            cmd_commit(' '.join(args[1:]), git_dir)
    elif cmd == 'log':
        cmd_log(git_dir)
    elif cmd == 'checkout':
        if not args:
            print('Укажите ветку, тег или коммит')
        else:
            cmd_checkout(args[0], git_dir)
    elif cmd == 'branch':
        cmd_branch(args, git_dir)
    elif cmd == 'status':
        cmd_status(git_dir)
    elif cmd == 'diff':
        cmd_diff(args, git_dir)
    elif cmd == 'merge':
        if not args:
            print('Укажите ветку для слияния')
        else:
            cmd_merge(args[0], git_dir)
    elif cmd == 'tag':
        cmd_tag(args, git_dir)
    elif cmd == 'gc':
        cmd_gc(git_dir)
    else:
        print(f'Неизвестная команда: {cmd}')