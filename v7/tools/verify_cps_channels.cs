// 只调用官方 0.56 客户版的正常写频封帧/解帧函数，不打开串口或窗口。
using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;

internal static class VerifyCpsChannels {
    private const BindingFlags Methods = BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic;

    private static int Main(string[] args) {
        if (args.Length != 2) {
            Console.Error.WriteLine("verify_cps_channels <CPS.exe> <replay_cps --vectors 的输出>");
            return 2;
        }
        Assembly cps = Assembly.LoadFrom(args[0]);
        Type channel = cps.GetTypes().Single(t => t.Name == "CPS_CHANNEL_INFO");
        if (Marshal.SizeOf(channel) != 64 || Marshal.OffsetOf(channel,"rx_qt").ToInt32() != 40 ||
            Marshal.OffsetOf(channel,"resv2").ToInt32() != 48 || Marshal.OffsetOf(channel,"signal").ToInt32() != 60 ||
            Marshal.OffsetOf(channel,"resv3").ToInt32() != 62)
            throw new InvalidDataException("公开信道结构或保留字段不相符");
        string[] names = {"CPS_VFO_INFO","CPS_FM_INFO","CPS_SW_INFO","CPS_GEN_INFO","CPS_CHANNEL_IDX_INFO",
                          "CPS_SCAN_INFO","CPS_DTMF_CONTACT_INFO","CPS_5TONE_CONTACT_INFO",
                          "CPS_APRS_Config","CPS_PreDefineMesg"};
        int[] sizes = {64,272,1040,296,16,128,24,24,256,256};
        for (int i=0; i<names.Length; ++i) {
            Type model = cps.GetTypes().Single(t => t.Name == names[i]);
            if (Marshal.SizeOf(model) != sizes[i])
                throw new InvalidDataException("官方参数结构长度不同 " + names[i]);
        }
        // 把同一幅 128×64 图编码为 Windows 自底向上的单色扫描线，实际调用客户版图像转换。
        byte[] bitmap = new byte[1024], pages = new byte[1024];
        for (int i=0; i<pages.Length; ++i) pages[i]=(byte)((i*53+9)&255);
        for (int y=0; y<64; ++y)
            for (int x=0; x<128; ++x)
                if ((pages[y/8*128+x] & (1 << (y%8))) != 0)
                    bitmap[(63-y)*16+x/8] |= (byte)(1 << (7-(x%8)));
        var orient = cps.GetType("K7.PictureConvert",true).GetMethod("ChangeScanDir",Methods);
        if (!pages.SequenceEqual((byte[])orient.Invoke(null,new object[]{bitmap})))
            throw new InvalidDataException("原厂位图转页方向不同");
        Type protocol = cps.GetType("K7.protocol_struct", true);
        MethodInfo frame = protocol.GetMethod("makefram", Methods);
        MethodInfo parse = protocol.GetMethod("PareData", Methods);
        int reads = 0, writes = 0;
        foreach (string line in File.ReadLines(args[1])) {
            byte[][] v = line.Split(' ').Select(Convert.FromBase64String).ToArray();
            byte[] q = v[0];
            byte[] tx = (byte[])frame.Invoke(null, new object[]{q});
            byte[] rx = (byte[])parse.Invoke(null, new object[]{v[2]});
            bool write = BitConverter.ToUInt16(q,0) == 709;
            if (!tx.SequenceEqual(v[1]) || rx == null || BitConverter.ToUInt16(rx,0) != (write ? 710 : 708) ||
                BitConverter.ToUInt32(rx,4) != BitConverter.ToUInt32(q,4) ||
                rx.Length != (write ? 8 : 12 + BitConverter.ToUInt16(q,8)))
                throw new InvalidDataException("官方收发与仿真不符");
            if (write) ++writes; else ++reads;
        }
        Console.WriteLine("CPS 0.56 普通写频封帧/解帧通过，读取 {0}，写入 {1}，记录 64 字节。",reads,writes);
        return reads == 234 && writes == 221 ? 0 : 1;
    }
}
