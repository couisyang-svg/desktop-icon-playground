param(
    [Parameter(Mandatory = $true)][ValidateSet('desktop','wallpaper','trash','choose-folder','choose-files','create-shortcut')][string]$Command,
    [string]$ItemPath,
    [string]$ShortcutPath
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

switch ($Command) {
    'desktop' {
        [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)
    }
    'create-shortcut' {
        $target = Get-Item -LiteralPath $ItemPath
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($ShortcutPath)
        if (Test-Path -LiteralPath $ShortcutPath) {
            if ($link.TargetPath -ne $target.FullName) { throw 'A different desktop shortcut already has this name.' }
        } else {
            $link.TargetPath = $target.FullName
            $link.WorkingDirectory = $target.DirectoryName
            $link.Description = 'Desktop Icon Playground'
            $link.IconLocation = $target.FullName + ',0'
            $link.Save()
        }
    }
    'wallpaper' {
        $path = (Get-ItemProperty -LiteralPath 'HKCU:\Control Panel\Desktop' -Name WallPaper).WallPaper
        Add-Type -AssemblyName System.Windows.Forms
        $screen = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
        @{
            path = $path
            screen = @{ width = $screen.Width; height = $screen.Height }
        } | ConvertTo-Json -Compress
    }
    'choose-folder' {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $owner = New-Object System.Windows.Forms.Form
        $owner.TopMost = $true
        $dialog.Description = 'Select a folder for pocketed files'
        $dialog.ShowNewFolderButton = $true
        $dialog.SelectedPath = $ItemPath
        try {
            $path = $null
            if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
                $path = $dialog.SelectedPath
            }
            @{ path = $path } | ConvertTo-Json -Compress
        } finally {
            $dialog.Dispose()
            $owner.Dispose()
        }
    }
    'choose-files' {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.OpenFileDialog
        $owner = New-Object System.Windows.Forms.Form
        $owner.TopMost = $true
        $dialog.Title = 'Choose files for the playground'
        $dialog.InitialDirectory = $ItemPath
        $dialog.CheckFileExists = $true
        $dialog.Multiselect = $true
        $dialog.DereferenceLinks = $false
        try {
            $paths = @()
            if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
                $paths = $dialog.FileNames
            }
            @{ paths = @($paths) } | ConvertTo-Json -Compress
        } finally {
            $dialog.Dispose()
            $owner.Dispose()
        }
    }
    'trash' {
        $item = Get-Item -LiteralPath $ItemPath -Force
        $root = [IO.Path]::GetPathRoot($item.FullName)
        if ((New-Object IO.DriveInfo($root)).DriveType -ne [IO.DriveType]::Fixed) {
            throw 'Windows Recycle Bin requires a local fixed drive.'
        }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Windows Recycle Bin operation refused for a reparse point.'
        }
        # Ask the Windows Shell to recycle explicitly. A failed recycle operation is an error.
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class PlaygroundRecycleBin
{
    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"),
        InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface ShellItem { }

    [ComImport, Guid("947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8"),
        InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface FileOperation
    {
        void Advise(IntPtr sink, out uint cookie);
        void Unadvise(uint cookie);
        void SetOperationFlags(uint flags);
        void SetProgressMessage([MarshalAs(UnmanagedType.LPWStr)] string message);
        void SetProgressDialog(IntPtr dialog);
        void SetProperties(IntPtr changes);
        void SetOwnerWindow(IntPtr window);
        void ApplyPropertiesToItem(ShellItem item);
        void ApplyPropertiesToItems(IntPtr items);
        void RenameItem(ShellItem item, [MarshalAs(UnmanagedType.LPWStr)] string name, IntPtr sink);
        void RenameItems(IntPtr items, [MarshalAs(UnmanagedType.LPWStr)] string name);
        void MoveItem(ShellItem item, ShellItem folder, [MarshalAs(UnmanagedType.LPWStr)] string name, IntPtr sink);
        void MoveItems(IntPtr items, ShellItem folder);
        void CopyItem(ShellItem item, ShellItem folder, [MarshalAs(UnmanagedType.LPWStr)] string name, IntPtr sink);
        void CopyItems(IntPtr items, ShellItem folder);
        void DeleteItem(ShellItem item, IntPtr sink);
        void DeleteItems(IntPtr items);
        void NewItem(ShellItem folder, uint attributes, [MarshalAs(UnmanagedType.LPWStr)] string name,
                     [MarshalAs(UnmanagedType.LPWStr)] string template, IntPtr sink);
        void PerformOperations();
        void GetAnyOperationsAborted([MarshalAs(UnmanagedType.Bool)] out bool aborted);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int SHCreateItemFromParsingName(string path, IntPtr context,
                                                          ref Guid iid, out ShellItem item);

    public static void Send(string path)
    {
        const uint silent = 0x0004;
        const uint allowUndo = 0x0040;
        const uint noErrorUi = 0x0400;
        const uint warnIfPermanent = 0x4000;
        const uint recycleOnDelete = 0x00080000;
        const uint earlyFailure = 0x00100000;

        ShellItem item = null;
        FileOperation operation = null;
        try
        {
            Guid itemId = typeof(ShellItem).GUID;
            Marshal.ThrowExceptionForHR(SHCreateItemFromParsingName(path, IntPtr.Zero, ref itemId, out item));
            Type shellOperation = Type.GetTypeFromCLSID(new Guid("3AD05575-8857-4850-9277-11B85BDB8E09"), true);
            operation = (FileOperation)Activator.CreateInstance(shellOperation);
            operation.SetOperationFlags(silent | allowUndo | noErrorUi | warnIfPermanent | recycleOnDelete | earlyFailure);
            operation.DeleteItem(item, IntPtr.Zero);
            operation.PerformOperations();
            bool aborted;
            operation.GetAnyOperationsAborted(out aborted);
            if (aborted) throw new InvalidOperationException("The Recycle Bin did not accept this item.");
        }
        finally
        {
            if (operation != null) Marshal.ReleaseComObject(operation);
            if (item != null) Marshal.ReleaseComObject(item);
        }
    }
}
'@
        [PlaygroundRecycleBin]::Send($item.FullName)
        if (Test-Path -LiteralPath $ItemPath) { throw 'Recycle Bin did not move the item.' }
        @{ trashPath = '' } | ConvertTo-Json -Compress
    }
}
