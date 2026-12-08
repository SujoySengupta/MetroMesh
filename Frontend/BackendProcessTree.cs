using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace MetroMesh;

internal static class BackendProcessTree
{
    private const uint SnapshotAllProcesses = 0x00000002;
    private const uint ErrorNoMoreFiles = 18;

    public static IReadOnlyList<int> GetDescendantProcessIds(int rootProcessId)
    {
        using SafeSnapshotHandle snapshot = CreateToolhelp32Snapshot(SnapshotAllProcesses, 0);
        if (snapshot.IsInvalid)
            throw new Win32Exception(Marshal.GetLastWin32Error());

        var childrenByParent = new Dictionary<int, List<int>>();
        var entry = new ProcessEntry32
        {
            Size = (uint)Marshal.SizeOf<ProcessEntry32>()
        };

        if (!Process32First(snapshot, ref entry))
        {
            int error = Marshal.GetLastWin32Error();
            if (error == ErrorNoMoreFiles)
                return Array.Empty<int>();
            throw new Win32Exception(error);
        }

        do
        {
            int processId = (int)entry.ProcessId;
            int parentProcessId = (int)entry.ParentProcessId;
            if (!childrenByParent.TryGetValue(parentProcessId, out List<int>? children))
            {
                children = new List<int>();
                childrenByParent.Add(parentProcessId, children);
            }

            children.Add(processId);
        }
        while (Process32Next(snapshot, ref entry));

        int nextError = Marshal.GetLastWin32Error();
        if (nextError != ErrorNoMoreFiles)
            throw new Win32Exception(nextError);

        var descendants = new List<int>();
        var visited = new HashSet<int>();
        AddDescendants(rootProcessId);
        return descendants;

        void AddDescendants(int parentProcessId)
        {
            if (!visited.Add(parentProcessId) ||
                !childrenByParent.TryGetValue(parentProcessId, out List<int>? children))
            {
                return;
            }

            foreach (int childProcessId in children)
            {
                AddDescendants(childProcessId);
                descendants.Add(childProcessId);
            }
        }
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern SafeSnapshotHandle CreateToolhelp32Snapshot(uint flags, uint processId);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, EntryPoint = "Process32FirstW", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Process32First(SafeSnapshotHandle snapshot, ref ProcessEntry32 entry);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, EntryPoint = "Process32NextW", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Process32Next(SafeSnapshotHandle snapshot, ref ProcessEntry32 entry);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(IntPtr handle);

    private sealed class SafeSnapshotHandle : SafeHandleZeroOrMinusOneIsInvalid
    {
        private SafeSnapshotHandle() : base(ownsHandle: true)
        {
        }

        protected override bool ReleaseHandle() => CloseHandle(handle);
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct ProcessEntry32
    {
        public uint Size;
        public uint Usage;
        public uint ProcessId;
        public UIntPtr DefaultHeapId;
        public uint ModuleId;
        public uint Threads;
        public uint ParentProcessId;
        public int BasePriority;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
        public string ExecutableFile;
    }
}
