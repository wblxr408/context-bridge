"""Windows-enforced limits for the single shared memory worker and descendants."""
import ctypes as c
from ctypes import wintypes as w
import os
import time
import uuid

class Basic(c.Structure):
    _fields_=[('process_time',c.c_int64),('job_time',c.c_int64),('flags',w.DWORD),
              ('min_ws',c.c_size_t),('max_ws',c.c_size_t),('active',w.DWORD),
              ('affinity',c.c_size_t),('priority',w.DWORD),('scheduling',w.DWORD)]
class IO(c.Structure):
    _fields_=[(name,c.c_uint64) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
class Extended(c.Structure):
    _fields_=[('basic',Basic),('io',IO),('process_memory',c.c_size_t),('job_memory',c.c_size_t),
              ('peak_process',c.c_size_t),('peak_job',c.c_size_t)]
class CPU(c.Structure):
    _fields_=[('flags',w.DWORD),('rate',w.DWORD)]
class Accounting(c.Structure):
    _fields_=[(n,c.c_int64) for n in ('user','kernel','period_user','period_kernel')]+[(n,w.DWORD) for n in ('faults','total','active','terminated')]
class ThreadEntry(c.Structure):
    _fields_=[('size',w.DWORD),('usage',w.DWORD),('thread_id',w.DWORD),('owner_pid',w.DWORD),
              ('base_priority',w.LONG),('delta_priority',w.LONG),('flags',w.DWORD)]

def resume_process(process):
    """Resume only after assignment; Popen closes the original primary thread handle."""
    api=c.WinDLL('kernel32',use_last_error=True)
    api.CreateToolhelp32Snapshot.argtypes=[w.DWORD,w.DWORD];api.CreateToolhelp32Snapshot.restype=w.HANDLE
    api.Thread32First.argtypes=[w.HANDLE,c.POINTER(ThreadEntry)]
    api.Thread32Next.argtypes=[w.HANDLE,c.POINTER(ThreadEntry)]
    api.OpenThread.argtypes=[w.DWORD,w.BOOL,w.DWORD];api.OpenThread.restype=w.HANDLE
    api.ResumeThread.argtypes=[w.HANDLE];api.ResumeThread.restype=w.DWORD
    api.CloseHandle.argtypes=[w.HANDLE]
    snapshot=api.CreateToolhelp32Snapshot(4,0)
    if snapshot==c.c_void_p(-1).value:raise c.WinError(c.get_last_error())
    resumed=0
    try:
        entry=ThreadEntry();entry.size=c.sizeof(entry)
        available=api.Thread32First(snapshot,c.byref(entry))
        while available:
            if entry.owner_pid==process.pid:
                thread=api.OpenThread(2,False,entry.thread_id)
                if not thread:raise c.WinError(c.get_last_error())
                try:
                    if api.ResumeThread(thread)==0xffffffff:raise c.WinError(c.get_last_error())
                    resumed+=1
                finally:api.CloseHandle(thread)
            available=api.Thread32Next(snapshot,c.byref(entry))
    finally:api.CloseHandle(snapshot)
    if not resumed:raise RuntimeError('No suspended worker thread could be resumed')

class JobBudget:
    def __init__(self,memory_mib=2048,cpu_percent=20):
        if os.name!='nt':raise RuntimeError('This resource budget requires Windows Job Objects')
        self.api=c.WinDLL('kernel32',use_last_error=True)
        self.api.CreateJobObjectW.argtypes=[c.c_void_p,w.LPCWSTR];self.api.CreateJobObjectW.restype=w.HANDLE
        self.api.SetInformationJobObject.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD]
        self.api.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
        self.api.QueryInformationJobObject.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD,c.c_void_p]
        self.api.CloseHandle.argtypes=[w.HANDLE]
        self.api.TerminateJobObject.argtypes=[w.HANDLE,w.UINT]
        self.name='Local\\EngineeringMemory-'+uuid.uuid4().hex
        self.handle=self.api.CreateJobObjectW(None,self.name)
        if not self.handle:raise c.WinError(c.get_last_error())
        try:
            info=Extended();info.basic.flags=0x2000|0x200
            # KILL_ON_JOB_CLOSE and JOB_MEMORY apply to every descendant.
            info.job_memory=int(memory_mib)*1024**2
            self._set(9,info)
            cpu=CPU(1|4,int(cpu_percent)*100);self._set(15,cpu)
        except BaseException:self.close();raise
    def _set(self,kind,info):
        if not self.api.SetInformationJobObject(self.handle,kind,c.byref(info),c.sizeof(info)):
            raise c.WinError(c.get_last_error())
    def assign(self,process):
        if not self.api.AssignProcessToJobObject(self.handle,w.HANDLE(int(process._handle))):
            raise c.WinError(c.get_last_error())
    def peak_bytes(self):
        info=Extended()
        if not self.api.QueryInformationJobObject(self.handle,9,c.byref(info),c.sizeof(info),None):
            raise c.WinError(c.get_last_error())
        return info.peak_job
    def close(self,*,wait=True):
        if self.handle:
            self.api.TerminateJobObject(self.handle,1)
            deadline=time.monotonic()+5
            while wait and time.monotonic()<deadline:
                info=Accounting()
                if not self.api.QueryInformationJobObject(self.handle,1,c.byref(info),c.sizeof(info),None) or info.active==0:break
                time.sleep(.02)
            self.api.CloseHandle(self.handle);self.handle=None

def join_worker_budget(name=None):
    """A venv launcher may create this interpreter before its parent is assigned."""
    name=name or os.environ.get('ENGINEERING_MEMORY_JOB')
    if not name:raise RuntimeError('Shared worker has no assigned Windows resource budget')
    api=c.WinDLL('kernel32',use_last_error=True)
    api.OpenJobObjectW.argtypes=[w.DWORD,w.BOOL,w.LPCWSTR];api.OpenJobObjectW.restype=w.HANDLE
    api.GetCurrentProcess.restype=w.HANDLE
    api.IsProcessInJob.argtypes=[w.HANDLE,w.HANDLE,c.POINTER(w.BOOL)]
    api.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
    api.CloseHandle.argtypes=[w.HANDLE]
    job=api.OpenJobObjectW(0x0001|0x0004,False,name)
    if not job:raise c.WinError(c.get_last_error())
    try:
        current=api.GetCurrentProcess();inside=w.BOOL()
        if not api.IsProcessInJob(current,job,c.byref(inside)):raise c.WinError(c.get_last_error())
        if not inside.value and not api.AssignProcessToJobObject(job,current):raise c.WinError(c.get_last_error())
    finally:api.CloseHandle(job)

def numeric_environment():
    return {'OPENBLAS_NUM_THREADS':'1','OPENBLAS_DEFAULT_NUM_THREADS':'1',
            'OMP_NUM_THREADS':'2','MKL_NUM_THREADS':'1','TOKENIZERS_PARALLELISM':'false',
            'BASIC_MEMORY_SEMANTIC_EMBEDDING_THREADS':'2','BASIC_MEMORY_SEMANTIC_EMBEDDING_PARALLEL':'1',
            'BASIC_MEMORY_SEMANTIC_EMBEDDING_BATCH_SIZE':'2',
            'BASIC_MEMORY_SEMANTIC_EMBEDDING_REQUEST_CONCURRENCY':'1',
            'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8'}
