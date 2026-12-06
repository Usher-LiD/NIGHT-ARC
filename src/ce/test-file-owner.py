"""Exercise the actual adapter release and Core end callback with both abort outcomes."""
from pathlib import Path
import subprocess
import sys
import tempfile


def function(path, name):
    text = Path(path).read_text()
    start = text.index("static void " + name + "(")
    return text[start:text.index("\n}", start) + 2]


code = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
typedef uint64_t u64;
struct device {int dummy;};
struct file {int dummy;};
typedef void (*vdin_nac_session_end_fn)(struct device *,u64,u64,bool);
struct vdin_nac_binding {vdin_nac_session_end_fn session_end;
    struct {u64 epoch;struct {u64 allocation_id;} slots[10];} view;};
struct vdin_dev_s {struct vdin_nac_binding *nac_binding;
    struct device *dev;struct file *nac_session_file;int fe_lock;};
struct nac_core_owner_pool {struct device *dev;u64 epoch,allocation_ids[10];
    bool file_managed,bound;};
static struct nac_core_owner_pool *nac_core_owner_active;
static int nac_core_owner_lock,nac_core_lookup_lock;
static int attempted,freed,woken,warnings,quarantines;
static void mutex_lock(int *lock){assert(!*lock);*lock=1;}
static void mutex_unlock(int *lock){assert(*lock);*lock=0;}
#define WRITE_ONCE(v,x) ((v)=(x))
#define WARN_ON(x) ((x)?(++warnings,1):0)
#define pr_info(...) (++quarantines)
#define wake_up_all(w) (++woken)
static int vdin_nac_pool_abort_core(struct vdin_dev_s *d,struct file *file){
    assert(d->nac_session_file==file && !d->fe_lock);
    if(attempted)return -16;
    d->nac_binding=NULL;return 0;
}
static void nac_core_owner_free(struct nac_core_owner_pool *o){
    assert(!o->bound && !nac_core_owner_active && !nac_core_lookup_lock);
    ++freed;
}
"""
code += function(sys.argv[2], "nac_core_file_ended")
code += "\n" + function(sys.argv[1], "vdin_nac_finish_file")
code += r"""
int main(void){
    struct device dev={0};
    struct file file={0};
    struct nac_core_owner_pool o={.dev=&dev,.epoch=17,.allocation_ids={91},.file_managed=true,.bound=true};
    struct vdin_nac_binding b={.session_end=nac_core_file_ended,.view={17,{{91}}}};
    struct vdin_dev_s d={&b,&dev,&file,0};
    nac_core_owner_active=&o;
    nac_core_file_ended(&dev,18,91,true);
    nac_core_file_ended(&dev,17,92,true);
    assert(warnings==2 && !freed && o.bound);
    vdin_nac_finish_file(&d,&file);
    assert(!d.nac_binding && !d.nac_session_file && freed==1 && woken==1);
    d.nac_binding=&b;d.nac_session_file=&file;nac_core_owner_active=&o;o.bound=true;
    attempted=1;
    vdin_nac_finish_file(&d,&file);
    assert(d.nac_binding==&b && nac_core_owner_active==&o && !o.bound);
    assert(!d.nac_session_file && freed==1 && quarantines==1 && woken==2);
    return 0;
}
"""
with tempfile.TemporaryDirectory() as tmp:
    src, exe = (Path(tmp) / n for n in ("file-owner.c", "test"))
    src.write_text(code)
    subprocess.run(["cc", "-std=gnu11", "-Wall", "-Werror", str(src), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
print("PASS: wrong epoch/allocation, prestart release, attempted backing quarantine, remove wakeup")
