using System.IO;
using System.Runtime.InteropServices;

namespace CadToolkit;

public static class Authenticode
{
    [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)]
    struct FileInfo {public uint Size;[MarshalAs(UnmanagedType.LPWStr)]public string Path;public IntPtr Handle,Subject;}
    [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)]
    struct TrustData {
        public uint Size;public IntPtr Policy,Sip;public uint UI,Revocation,Choice;public IntPtr File;
        public uint StateAction;public IntPtr State,Url;public uint Flags,Context;public IntPtr Settings;
    }
    [DllImport("wintrust.dll",ExactSpelling=true,PreserveSig=true)]
    static extern int WinVerifyTrust(IntPtr window,ref Guid action,ref TrustData data);
    public static void Verify(string path){
        var file=new FileInfo{Size=(uint)Marshal.SizeOf<FileInfo>(),Path=path};
        IntPtr pointer=Marshal.AllocHGlobal(Marshal.SizeOf<FileInfo>());
        try{
            Marshal.StructureToPtr(file,pointer,false);
            var data=new TrustData{Size=(uint)Marshal.SizeOf<TrustData>(),UI=2,Choice=1,File=pointer,StateAction=1,Revocation=1,Flags=0x80};
            var action=new Guid("00AAC56B-CD44-11d0-8CC2-00C04FC295EE");
            try{if(WinVerifyTrust(new IntPtr(-1),ref action,ref data)!=0)throw new InvalidDataException("安裝程式未通過 Windows 程式簽章驗證。");}
            finally{data.StateAction=2;WinVerifyTrust(new IntPtr(-1),ref action,ref data);}
        }finally{Marshal.DestroyStructure<FileInfo>(pointer);Marshal.FreeHGlobal(pointer);}
    }
}
