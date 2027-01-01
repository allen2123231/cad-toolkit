using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Windows.Automation;

namespace CadToolkit;

internal static class CadDialogAutomation
{
    const string Changed = "DIALOG_CHANGED", Missing = "CONTROL_NOT_FOUND", Failed = "UIA_ACTION_FAILED";
    static object Failure(string code,string error) => new {ok=false,code,error};
    static object Mismatch() => Failure("TARGET_PROCESS_MISMATCH","目標 CAD 程序或視窗身分不符，已拒絕 UIA 操作。");

    public static int Run(string[] args)
    {
        object result;
        try { result=Task.Run(()=>Execute(args)).GetAwaiter().GetResult(); }
        catch(ElementNotAvailableException) { result=Failure(Changed,"彈窗已關閉或變更。"); }
        catch(Exception ex) { result=Failure(Failed,ex.Message); }
        Console.WriteLine(JsonSerializer.Serialize(result));
        return 0;
    }

    sealed record Target(int Pid,double Start,nint Owner)
    {
        public bool Valid() => Belongs(Owner,Pid) && StartSeconds(Pid)==Start;
    }

    static double? StartSeconds(int pid)
    {
        try {
            using var process=Process.GetProcessById(pid);
            return (process.StartTime.ToUniversalTime()-DateTime.UnixEpoch).TotalSeconds;
        } catch { return null; }
    }

    static object Execute(string[] args)
    {
        if(args.Length%2!=1 || args[0] is not ("inspect" or "respond"))
            return Failure(Failed,"無效的彈窗操作。");
        var options=new Dictionary<string,string>();
        var checks=new Dictionary<string,bool>(StringComparer.OrdinalIgnoreCase);
        for(int i=1;i<args.Length;i+=2) {
            string flag=args[i], value=args[i+1].Trim();
            if(flag=="--checkbox") {
                int index=value.LastIndexOf('=');
                if(index<=0 || !bool.TryParse(value[(index+1)..],out bool desired) ||
                    !checks.TryAdd(value[..index].Trim(),desired))
                    return Failure(Missing,"核取方塊參數不正確。");
            } else if(flag is not ("--pid" or "--process-start" or "--owner-hwnd" or "--dialog-token" or "--button" or "--selection")
                || !options.TryAdd(flag,value)) return Failure(Failed,"無效或重複的參數。");
        }
        if(!int.TryParse(options.GetValueOrDefault("--pid"),out int pid) || pid<=0 ||
            !long.TryParse(options.GetValueOrDefault("--owner-hwnd"),out long owner) || !Belongs((nint)owner,pid) ||
            !double.TryParse(options.GetValueOrDefault("--process-start"),NumberStyles.Float,CultureInfo.InvariantCulture,out double expected) ||
            !double.IsFinite(expected) || StartSeconds(pid) is not double start || Math.Abs(expected-start)>0.15)
            return Mismatch();

        var target=new Target(pid,start,(nint)owner);
        var dialog=Inspect(target,options.ContainsKey("--selection"));
        if(args[0]=="inspect") return new {ok=true,found=dialog!=null,dialog=dialog?.Description()};
        string? token=options.GetValueOrDefault("--dialog-token"), selection=options.GetValueOrDefault("--selection");
        string button=options.GetValueOrDefault("--button","");
        object ChangedDialog() => Failure(Changed,"彈窗已關閉或變更。");
        if(dialog==null || dialog.Token!=token) return ChangedDialog();
        if(dialog.Button(button)==null || checks.Keys.Any(label=>dialog.Check(label)==null))
            return Failure(Missing,"找不到唯一符合的按鈕或核取方塊。");

        if(selection!=null) {
            if(selection.Length==0 || !dialog.Select(selection)) return Failure(Missing,"找不到符合的選項。");
            dialog=Inspect(target);
            if(dialog==null || dialog.Token!=token) return ChangedDialog();
        }
        foreach(var (label,desired) in checks) {
            var box=dialog.Check(label);
            if(box==null) return Failure(Missing,"找不到核取方塊。");
            var state=desired ? ToggleState.On : ToggleState.Off;
            if(box.State()==state) continue;
            box.Toggle();
            if(box.State()!=state) return Failure(Failed,"無法設定核取方塊。");
            dialog=Inspect(target);
            if(dialog==null || dialog.Token!=token) return ChangedDialog();
        }
        var command=dialog.Button(button);
        if(command==null) return Failure(Missing,"找不到符合的按鈕。");
        string method=command.Invoke();
        return new {ok=true,dialog_title=dialog.Title,action=new {button=command.Name,selection},method};
    }

    static bool Belongs(nint hwnd,int pid) =>
        hwnd!=0 && GetWindowThreadProcessId(hwnd,out int actual)!=0 && actual==pid;
    static bool ChildOf(nint child,nint dialog,int pid) =>
        Belongs(dialog,pid) && Belongs(child,pid) && IsChild(dialog,child);
    static bool Owned(nint hwnd,Target target)
    {
        for(int i=0;i<4;i++) {
            hwnd=GetWindow(hwnd,GW_OWNER);
            if(!Belongs(hwnd,target.Pid)) break;
            if(hwnd==target.Owner) return true;
        }
        return false;
    }

    static Dialog? Inspect(Target target,bool selecting=false)
    {
        if(!target.Valid()) throw new ElementNotAvailableException();
        var windows=new List<nint>();
        EnumWindows((hwnd,_)=>{
            if(hwnd!=target.Owner && Belongs(hwnd,target.Pid) && IsWindowVisible(hwnd) && IsWindowEnabled(hwnd))
                windows.Add(hwnd);
            return true;
        },0);

        // Prefer the actual owner chain. Some native task dialogs omit GW_OWNER.
        foreach(var hwnd in windows.OrderByDescending(h=>Owned(h,target))) {
            if(!Belongs(hwnd,target.Pid)) continue;
            bool owned=Owned(hwnd,target);
            if(!owned && (IsWindowEnabled(target.Owner) || GetWindow(hwnd,GW_OWNER)!=0)) continue;
            string cls=Class(hwnd);
            // Create the no-focus client first. A managed-first lookup can
            // leave the provider using UIA's default focus behavior for writes.
            var background=new Background(hwnd);
            var children=new List<nint>();
            EnumChildWindows(hwnd,(child,_)=>{
                if(ChildOf(child,hwnd,target.Pid) && IsWindowVisible(child)) children.Add(child);
                return true;
            },0);
            foreach(var child in children)
                if(IgnoreCase.Equals(Class(child),"Button")) background.PrepareButton(child);
            var root=AutomationElement.FromHandle(hwnd);
            if(root==null || root.Current.ProcessId!=target.Pid) continue;
            if(cls is not ("#32770" or "TaskDialog") && !(owned && !IsWindowEnabled(target.Owner))
                && !(root.TryGetCurrentPattern(WindowPattern.Pattern,out var pattern) && ((WindowPattern)pattern).Current.IsModal))
                continue;
            var title=root.Current.Name.Trim();
            if(title.Length==0) title=WindowText(hwnd);
            var dialog=new Dialog(target,hwnd,title,cls,background);
            dialog.Read(root,children,selecting);
            return dialog;
        }
        return null;
    }

    sealed record Control(string Name,AutomationElement Element);
    sealed record Box(string Name,Func<ToggleState> State,Action Toggle);
    sealed record Command(string Name,string FullText,Func<string> Invoke);
    sealed record NativeButton(nint Hwnd,string Name,string FullText);
    static readonly StringComparer IgnoreCase=StringComparer.OrdinalIgnoreCase;
    static string Plain(string label) =>
        Regex.Replace(label.Replace("&",""),@"\s*(?:\([a-zA-Z0-9]\)|…|\.{3})\s*","").Trim();

    sealed class Dialog(Target target,nint hwnd,string title,string cls,Background background)
    {
        public string Title => title;
        readonly List<Control> items=new(),edits=new();
        readonly List<Command> buttons=new();
        IEnumerable<string> ButtonNames => buttons.Select(b=>b.Name).Distinct(IgnoreCase);
        readonly List<Box> boxes=new();
        readonly List<string> messages=new();
        readonly List<NativeItem> native=new();
        public string Token {
            get {
                string input=FormattableString.Invariant($"{target.Pid}|{target.Start:R}|{hwnd}|{title}|{string.Join("|",ButtonNames)}");
                return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(input)))[..16].ToLowerInvariant();
            }
        }

        public object Description() => new {
            dialog_token=Token,hwnd=hwnd.ToInt64(),title,class_name=cls,
            messages=messages.Except(ButtonNames,IgnoreCase).ToArray(),
            buttons=ButtonNames.ToArray(),
            list_items=items.Select(i=>i.Name).Concat(native.Select(i=>i.Name)).Distinct(IgnoreCase).Take(200).ToArray(),
            checkboxes=boxes.Select(b=>new {label=b.Name,@checked=b.State()==ToggleState.On}).ToArray()
        };

        string Primary(string text)
        {
            var lines=text.Split('\n',StringSplitOptions.TrimEntries|StringSplitOptions.RemoveEmptyEntries);
            messages.AddRange(lines.Skip(1));
            return lines[0];
        }

        public void Read(AutomationElement root,List<nint> children,bool selecting)
        {
            // Batch cross-process property reads, especially on large font lists.
            var request=new CacheRequest();
            request.Add(AutomationElement.NameProperty);
            request.Add(AutomationElement.ControlTypeProperty);
            request.Add(AutomationElement.ClassNameProperty);
            var filter=new PropertyCondition(AutomationElement.ProcessIdProperty,target.Pid);
            AutomationElementCollection controls;
            using(request.Activate()) controls=root.FindAll(TreeScope.Descendants,filter);
            foreach(AutomationElement element in controls) {
                var current=element.Cached;
                var type=current.ControlType;
                string name=current.Name.Trim();
                if((type==ControlType.ComboBox || type==ControlType.Edit) && !element.Current.IsPassword)
                    edits.Add(new(name,element));
                if(type==ControlType.DataItem && name.Length==0)
                    name=element.FindFirst(TreeScope.Descendants,new AndCondition(filter,
                        new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Text)))?.Current.Name.Trim() ?? "";
                if(type==ControlType.Document && name.Length==0 && element.TryGetCurrentPattern(TextPattern.Pattern,out var document))
                    name=((TextPattern)document).DocumentRange.GetText(4096).Trim();
                if(name.Length==0) continue;
                if(type==ControlType.Button && TreeWalker.ControlViewWalker.GetParent(element)?.Current.ControlType==ControlType.TitleBar)
                    continue;
                if(type==ControlType.Button || type==ControlType.Hyperlink || current.ClassName.Contains("CommandLink",StringComparison.OrdinalIgnoreCase))
                    buttons.Add(new(Primary(name),name,()=>InvokeManaged(element)));
                else if(type==ControlType.Text || type==ControlType.Document)
                    messages.Add(name);
                else if(type==ControlType.ListItem || type==ControlType.DataItem)
                    items.Add(new(name,element));
                else if(type==ControlType.CheckBox && element.TryGetCurrentPattern(TogglePattern.Pattern,out var toggle))
                    boxes.Add(new(name,()=>((TogglePattern)toggle).Current.ToggleState,()=>{
                        Verify(element);
                        background.Pattern<Background.IToggle>(element,TogglePattern.Pattern).Toggle();
                    }));
            }
            ReadNativeControls(children);
            if(cls=="#32770") ReadNativeItems(hwnd,target.Pid,children,native,selecting?4096:200);
        }

        void ReadNativeControls(List<nint> children)
        {
            bool direct=cls is "TaskDialog" or "DirectUIHWND";
            var nativeButtons=new List<NativeButton>();
            var nativeBoxes=new List<Box>();
            foreach(nint child in children) {
                if(!ChildOf(child,hwnd,target.Pid) || !IsWindowVisible(child)) continue;
                string kind=Class(child);
                if(IgnoreCase.Equals(kind,"DirectUIHWND")) direct=true;
                if(IgnoreCase.Equals(kind,"Static") || IgnoreCase.Equals(kind,"SysLink")) {
                    string text=WindowText(child);
                    if(text.Length>0) messages.Add(text);
                }
                if(!IgnoreCase.Equals(kind,"Button")) continue;
                string full=WindowText(child);
                if(full.Length==0) continue;
                switch(GetWindowLongW(child,GWL_STYLE)&BS_TYPEMASK) {
                    case 2 or 3 or 5 or 6: // check box or three-state
                        if(!boxes.Any(b=>IgnoreCase.Equals(Plain(b.Name),Plain(full))))
                            nativeBoxes.Add(new(full,()=>NativeState(child),()=>{
                                VerifyButton(child,full);
                                if(!Send(child,BM_CLICK,0,0,out _)) throw new InvalidOperationException("無法切換核取方塊。");
                            }));
                        break;
                    case 0 or 1 or 0xC or 0xD or 0xE or 0xF: // push, split or command link
                        nativeButtons.Add(new(child,Primary(full),full));
                        break;
                }
            }
            boxes.AddRange(nativeBoxes);
            // Keep same-label siblings ambiguous. Only merge across providers.
            foreach(var button in nativeButtons) {
                int index=buttons.FindIndex(b=>IgnoreCase.Equals(Plain(b.Name),Plain(button.Name)));
                if(index>=0) buttons.RemoveAt(index);
            }
            foreach(var button in nativeButtons)
                buttons.Add(new(button.Name,button.FullText,()=>InvokeNative(button)));
            if(!direct) return;
            var extra=new List<Command>();
            foreach(var (element,type,name) in background.Read(target.Pid)) {
                if(type==ControlType.Text.Id) messages.Add(name);
                else {
                    string primary=Primary(name);
                    if(!buttons.Any(b=>IgnoreCase.Equals(Plain(b.Name),Plain(primary))))
                        extra.Add(new(primary,name,()=>{
                            VerifyDialog();
                            background.Invoke(element,target.Pid);
                            return "uia_invoke";
                        }));
                }
            }
            buttons.AddRange(extra);
        }

        ToggleState NativeState(nint child)
        {
            if(!ChildOf(child,hwnd,target.Pid) || !Send(child,BM_GETCHECK,0,0,out var state))
                throw new ElementNotAvailableException();
            return (ToggleState)(int)state;
        }

        void VerifyButton(nint child,string? full=null)
        {
            VerifyDialog();
            if(!ChildOf(child,hwnd,target.Pid) || !IsWindowVisible(child) || !IsWindowEnabled(child)
                || !IgnoreCase.Equals(Class(child),"Button") || (full!=null && WindowText(child)!=full))
                throw new ElementNotAvailableException();
        }

        string PostClick(nint child,string? full=null)
        {
            VerifyButton(child,full);
            if(!PostMessageW(child,BM_CLICK,0,0)) throw new InvalidOperationException("按鈕不支援背景操作。");
            return "win32_bm_click";
        }

        string InvokeNative(NativeButton button)
        {
            VerifyButton(button.Hwnd,button.FullText);
            nint parent=GetParent(button.Hwnd);
            // Inactive TaskDialog CommandLinks under CtrlNotifySink swallow UIA Invoke/BM_CLICK;
            // posting BN_CLICKED directly to CtrlNotifySink activates the button in the background.
            if(ChildOf(parent,hwnd,target.Pid) && IgnoreCase.Equals(Class(parent),"CtrlNotifySink")) {
                int command=GetDlgCtrlID(button.Hwnd)&0xffff;
                if(!PostMessageW(parent,WM_COMMAND,command,button.Hwnd))
                    throw new InvalidOperationException("按鈕不支援背景操作。");
                return "win32_wm_command";
            }
            return background.InvokeHandle(button.Hwnd,target.Pid) ? "uia_invoke" : PostClick(button.Hwnd,button.FullText);
        }

        string InvokeManaged(AutomationElement element)
        {
            Verify(element);
            if(!(bool)element.GetCurrentPropertyValue(AutomationElement.IsInvokePatternAvailableProperty))
                return PostClick(element.Current.NativeWindowHandle);
            background.Pattern<Background.IInvoke>(element,InvokePattern.Pattern).Invoke();
            return "uia_invoke";
        }

        void VerifyDialog()
        {
            if(!target.Valid() || !Belongs(hwnd,target.Pid) || !IsWindowVisible(hwnd) || !IsWindowEnabled(hwnd)
                || (!Owned(hwnd,target) && (IsWindowEnabled(target.Owner) || GetWindow(hwnd,GW_OWNER)!=0)))
                throw new ElementNotAvailableException();
        }

        public void Verify(AutomationElement element)
        {
            VerifyDialog();
            if(element.Current.ProcessId!=target.Pid) throw new ElementNotAvailableException();
            if(!element.Current.IsEnabled) throw new InvalidOperationException("控制項目前無法操作。");
        }

        static T? Match<T>(IEnumerable<T> controls,Func<T,string> name,string label,Func<T,string>? full=null) where T:class
        {
            if(string.IsNullOrWhiteSpace(label)) return null;
            if(full!=null && label.Contains('\n')) name=full;
            var found=controls.Where(c=>IgnoreCase.Equals(name(c).ReplaceLineEndings(),label.ReplaceLineEndings())).Take(2).ToArray();
            string plain=Plain(label).ReplaceLineEndings();
            if(found.Length==0 && plain.Length>0)
                found=controls.Where(c=>IgnoreCase.Equals(Plain(name(c)).ReplaceLineEndings(),plain)).Take(2).ToArray();
            return found.Length==1 ? found[0] : null;
        }
        public Command? Button(string label) => Match(buttons,b=>b.Name,label,b=>b.FullText);
        public Box? Check(string label) => Match(boxes,b=>b.Name,label);

        public bool Select(string requested)
        {
            string file=Path.GetFileName(requested);
            int Rank(string text) {
                if(IgnoreCase.Equals(text,requested)) return 0;
                string basename=Path.GetFileName(text);
                if(file.Length==0) return 3;
                if(IgnoreCase.Equals(basename,file)) return 1;
                return basename.StartsWith(file,StringComparison.OrdinalIgnoreCase) ? 2 : 3;
            }
            var candidates=items.Select(i=>i.Name).Concat(native.Select(i=>i.Name)).Distinct(IgnoreCase)
                .Where(n=>Rank(n)<3).OrderBy(Rank).Take(2).ToArray();
            if(candidates.Length>0) {
                if(candidates.Length>1 && Rank(candidates[0])==Rank(candidates[1])) return false;
                string name=candidates[0];
                var item=items.SingleOrDefault(i=>IgnoreCase.Equals(name,i.Name));
                if(item!=null && (bool)item.Element.GetCurrentPropertyValue(AutomationElement.IsSelectionItemPatternAvailableProperty)) {
                    Verify(item.Element);
                    background.Pattern<Background.ISelectionItem>(item.Element,SelectionItemPattern.Pattern).Select();
                    if(!(bool)item.Element.GetCurrentPropertyValue(SelectionItemPattern.IsSelectedProperty)) throw new InvalidOperationException("無法選取指定項目。");
                    return true;
                }
                var classic=native.SingleOrDefault(i=>IgnoreCase.Equals(name,i.Name));
                if(classic!=null) {
                    VerifyDialog();
                    classic.Select(hwnd,target.Pid);
                    return true;
                }
            }
            // Never write arbitrary text to an unrelated edit box.
            var editable=edits.Where(e=>Regex.IsMatch(e.Name+" "+e.Element.Current.AutomationId,
                @"font|file|字型|字體|檔名|文件名|shx",RegexOptions.IgnoreCase))
                .Where(e=>e.Element.TryGetCurrentPattern(ValuePattern.Pattern,out var p) && !((ValuePattern)p).Current.IsReadOnly)
                .OrderByDescending(e=>e.Element.Current.ControlType==ControlType.ComboBox).FirstOrDefault();
            if(editable==null) return false;
            Verify(editable.Element);
            var value=(ValuePattern)editable.Element.GetCurrentPattern(ValuePattern.Pattern);
            background.Pattern<Background.IValue>(editable.Element,ValuePattern.Pattern).SetValue(requested);
            if(!IgnoreCase.Equals(value.Current.Value,requested)) throw new InvalidOperationException("無法設定替換檔名。");
            return true;
        }
    }

    // Managed UIA pattern calls can briefly activate the target, even when the
    // foreground HWND is unchanged afterwards. Use UIAutomationClient.h's
    // IUIAutomation2 for writes and DirectUI controls missing from managed UIA.
    sealed class Background(nint hwnd)
    {
        static readonly IUIAutomation2 Client=CreateClient();
        readonly IElement root=Client.ElementFromHandle(hwnd);
        static IUIAutomation2 CreateClient()
        {
            var type=Type.GetTypeFromCLSID(new Guid("e22ad333-b25f-460c-83d0-0581107395c9"),true)!;
            var client=(IUIAutomation2)Activator.CreateInstance(type)!;
            client.PutAutoSetFocus(0);
            if(client.GetAutoSetFocus()!=0) throw new InvalidOperationException("無法關閉自動切換焦點。");
            return client;
        }

        public T Pattern<T>(AutomationElement control,AutomationPattern pattern) where T:class
        {
            var condition=Client.CreatePropertyCondition(AutomationElement.RuntimeIdProperty.Id,control.GetRuntimeId());
            var element=root.FindFirst(TreeScope.Descendants,condition);
            if(element==null || element.CurrentProcessId()!=control.Current.ProcessId)
                throw new ElementNotAvailableException();
            Guid iid=typeof(T).GUID;
            return (T)element.GetCurrentPatternAs(pattern.Id,ref iid);
        }

        public IEnumerable<(IElement Element,int Type,string Name)> Read(int pid)
        {
            if(root.CurrentProcessId()!=pid) throw new ElementNotAvailableException();
            var controls=root.FindAll(TreeScope.Descendants,Client.CreateTrueCondition());
            int count=controls.Length();
            for(int i=0;i<count;i++) {
                var element=controls.GetElement(i);
                int process=element.CurrentProcessId();
                if(process!=pid && process!=0) continue;
                int type=element.CurrentControlType();
                if(type!=ControlType.Text.Id && type!=ControlType.Button.Id && type!=ControlType.Hyperlink.Id) continue;
                if(type==ControlType.Button.Id && Client.ControlViewWalker().GetParentElement(element)?.CurrentControlType()==ControlType.TitleBar.Id)
                    continue;
                string name=element.CurrentName()?.Trim() ?? "";
                if(name.Length>0) yield return (element,type,name);
            }
        }

        public void Invoke(IElement element,int pid)
        {
            int process=element.CurrentProcessId();
            if(root.CurrentProcessId()!=pid || (process!=pid && process!=0)) throw new ElementNotAvailableException();
            if(element.CurrentIsEnabled()==0) throw new InvalidOperationException("控制項目前無法操作。");
            Guid iid=typeof(IInvoke).GUID;
            var invoke=element.GetCurrentPatternAs(InvokePattern.Pattern.Id,ref iid) as IInvoke;
            if(invoke==null) throw new NotSupportedException();
            invoke.Invoke();
        }

        readonly Dictionary<nint,IElement> prepared=new();
        public void PrepareButton(nint child)
        {
            try { prepared[child]=Client.ElementFromHandle(child); }
            catch(COMException) { /* A Win32-only control can still receive BM_CLICK. */ }
        }
        public bool InvokeHandle(nint child,int pid)
        {
            try {
                if(!prepared.TryGetValue(child,out var element) || element==null) return false;
                Invoke(element,pid);
                return true;
            } catch(Exception ex) when(ex is COMException or NotSupportedException or InvalidCastException) {
                return false;
            }
        }

        // Unused slots preserve the Windows SDK IUnknown vtable order.
        [ComImport,Guid("34723aff-0c9d-49d0-9896-7ab52df8cd8a"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface IUIAutomation2
        {
            void CompareElements(); void CompareRuntimeIds(); void GetRootElement();
            IElement ElementFromHandle(nint hwnd);
            void ElementFromPoint(); void GetFocusedElement(); void GetRootElementBuildCache();
            void ElementFromHandleBuildCache(); void ElementFromPointBuildCache(); void GetFocusedElementBuildCache();
            void CreateTreeWalker(); ITreeWalker ControlViewWalker(); void ContentViewWalker(); void RawViewWalker();
            void RawViewCondition(); void ControlViewCondition(); void ContentViewCondition(); void CreateCacheRequest();
            ICondition CreateTrueCondition(); void CreateFalseCondition();
            ICondition CreatePropertyCondition(int property,[MarshalAs(UnmanagedType.Struct)]object value);
            void CreatePropertyConditionEx(); void CreateAndCondition(); void CreateAndConditionFromArray();
            void CreateAndConditionFromNativeArray(); void CreateOrCondition(); void CreateOrConditionFromArray();
            void CreateOrConditionFromNativeArray(); void CreateNotCondition(); void AddAutomationEventHandler();
            void RemoveAutomationEventHandler(); void AddPropertyChangedEventHandlerNativeArray();
            void AddPropertyChangedEventHandler(); void RemovePropertyChangedEventHandler(); void AddStructureChangedEventHandler();
            void RemoveStructureChangedEventHandler(); void AddFocusChangedEventHandler(); void RemoveFocusChangedEventHandler();
            void RemoveAllEventHandlers(); void IntNativeArrayToSafeArray(); void IntSafeArrayToNativeArray();
            void RectToVariant(); void VariantToRect(); void SafeArrayToRectNativeArray(); void CreateProxyFactoryEntry();
            void ProxyFactoryMapping(); void GetPropertyProgrammaticName(); void GetPatternProgrammaticName();
            void PollForPotentialSupportedPatterns(); void PollForPotentialSupportedProperties(); void CheckNotSupported();
            void ReservedNotSupportedValue(); void ReservedMixedAttributeValue(); void ElementFromIAccessible();
            void ElementFromIAccessibleBuildCache();
            int GetAutoSetFocus();
            void PutAutoSetFocus(int enabled);
        }
        [ComImport,Guid("352ffba8-0973-437c-a61f-f64cafd81df9"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface ICondition {}
        [ComImport,Guid("14314595-b4bc-4055-95f2-58f2e42c9855"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IElementArray { int Length(); IElement GetElement(int index); }
        [ComImport,Guid("4042c624-389c-4afc-a630-9df854a541fc"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface ITreeWalker { IElement? GetParentElement(IElement element); }
        [ComImport,Guid("d22108aa-8ac5-49a5-837b-37bbb3d7591e"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IElement
        {
            void UnusedFocusSlot(); void GetRuntimeId();
            IElement? FindFirst(TreeScope scope,ICondition condition);
            IElementArray FindAll(TreeScope scope,ICondition condition);
            void FindFirstBuildCache(); void FindAllBuildCache(); void BuildUpdatedCache();
            void GetCurrentPropertyValue(); void GetCurrentPropertyValueEx(); void GetCachedPropertyValue();
            void GetCachedPropertyValueEx();
            [return:MarshalAs(UnmanagedType.IUnknown)] object GetCurrentPatternAs(int pattern,ref Guid iid);
            void GetCachedPatternAs();
            [return:MarshalAs(UnmanagedType.IUnknown)] object GetCurrentPattern(int pattern);
            void GetCachedPattern(); void GetCachedParent(); void GetCachedChildren();
            int CurrentProcessId();
            int CurrentControlType();
            void CurrentLocalizedControlType();
            [return:MarshalAs(UnmanagedType.BStr)] string? CurrentName();
            void CurrentAcceleratorKey(); void CurrentAccessKey(); void CurrentHasKeyboardFocus(); void CurrentIsKeyboardFocusable();
            int CurrentIsEnabled();
        }
        [ComImport,Guid("fb377fbe-8ea6-46d5-9c73-6499642d3059"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IInvoke { void Invoke(); }
        [ComImport,Guid("94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IToggle { void Toggle(); }
        [ComImport,Guid("a8efa66a-0fda-421a-9194-38021f3578ea"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface ISelectionItem { void Select(); }
        [ComImport,Guid("a94cd8b1-0844-4cd6-9d2d-640537ab39e9"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IValue { void SetValue([MarshalAs(UnmanagedType.BStr)]string text); }
    }

    // Classic SHX dialogs may expose no UIA list items. Use bounded synchronous
    // reads and selection notifications, and post the final dismissal asynchronously.
    sealed record NativeItem(nint List,bool Combo,int Index,string Name)
    {
        public void Select(nint dialog,int pid)
        {
            nint parent=GetParent(List);
            if(!ChildOf(List,dialog,pid) || (parent!=dialog && !ChildOf(parent,dialog,pid))
                || !IsWindowEnabled(List) || ReadItem(List,Combo,Index)!=Name)
                throw new ElementNotAvailableException();
            if(!Send(List,Combo?CB_SETCURSEL:LB_SETCURSEL,Index,0,out var selected))
                throw new InvalidOperationException("無法選取指定項目。");
            if(selected==-1 && ChildOf(List,dialog,pid)) {
                // Some controls implement string selection only. Require the
                // previously validated index, never confirm a different prefix.
                nint text=Marshal.StringToHGlobalUni(Name);
                try {
                    if(!Send(List,Combo?CB_SELECTSTRING:LB_SELECTSTRING,Index-1,text,out selected))
                        throw new InvalidOperationException("無法選取指定項目。");
                } finally { Marshal.FreeHGlobal(text); }
            }
            if(selected!=Index)
                throw new InvalidOperationException("無法選取指定項目。");
            int notification=Combo?CBN_SELCHANGE:LBN_SELCHANGE;
            int command=(GetDlgCtrlID(List)&0xffff) | (notification<<16);
            if(!Belongs(parent,pid) || !ChildOf(List,dialog,pid) || !Send(parent,WM_COMMAND,command,List,out _))
                throw new InvalidOperationException("無法通知彈窗選項已變更。");
        }
    }

    static void ReadNativeItems(nint dialog,int pid,List<nint> children,List<NativeItem> items,int limit)
    {
        foreach(nint child in children) {
            if(!ChildOf(child,dialog,pid)) continue;
            string cls=Class(child);
            bool combo=IgnoreCase.Equals(cls,"ComboBox");
            if(!combo && !IgnoreCase.Equals(cls,"ListBox")) continue;
            // Owner-drawn controls without HASSTRINGS return item data, not UTF-16.
            int style=GetWindowLongW(child,-16);
            if((style&0x30)!=0 && (style&(combo?0x200:0x40))==0) continue;
            if(!Send(child,combo?CB_GETCOUNT:LB_GETCOUNT,0,0,out nint count)) continue;
            for(int index=0;index<count && index<limit;index++) {
                if(!ChildOf(child,dialog,pid)) break;
                var name=ReadItem(child,combo,index);
                if(name==null) break;
                if(name.Length>0) items.Add(new(child,combo,index,name));
            }
        }
    }

    static string? ReadItem(nint list,bool combo,int index)
    {
        if(!Send(list,combo?CB_GETLBTEXTLEN:LB_GETTEXTLEN,index,0,out var length) || length<0 || length>32767)
            return null;
        nint buffer=Marshal.AllocHGlobal(checked(((int)length+1)*2));
        try {
            if(!Send(list,combo?CB_GETLBTEXT:LB_GETTEXT,index,buffer,out var copied) || copied<0 || copied>length)
                return null;
            return Marshal.PtrToStringUni(buffer,(int)copied)?.Trim();
        } finally { Marshal.FreeHGlobal(buffer); }
    }

    static bool Send(nint hwnd,uint msg,nint w,nint l,out nint result) =>
        SendMessageTimeoutW(hwnd,msg,w,l,SMTO_ABORTIFHUNG,500,out result)!=0;
    static string Class(nint hwnd) {
        var buffer=new StringBuilder(256);
        GetClassNameW(hwnd,buffer,buffer.Capacity);
        return buffer.ToString();
    }

    static string WindowText(nint hwnd) {
        var text=new StringBuilder(4096);
        GetWindowTextW(hwnd,text,text.Capacity);
        return text.ToString().Trim();
    }
    const int GWL_STYLE=-16,BS_TYPEMASK=0xF;
    const uint GW_OWNER=4,SMTO_ABORTIFHUNG=2,BM_GETCHECK=0xF0,BM_CLICK=0xF5,WM_COMMAND=0x111;
    const uint LB_GETCOUNT=0x18B,LB_GETTEXTLEN=0x18A,LB_GETTEXT=0x189,LB_SETCURSEL=0x186;
    const uint CB_GETCOUNT=0x146,CB_GETLBTEXTLEN=0x149,CB_GETLBTEXT=0x148,CB_SETCURSEL=0x14E;
    const uint LB_SELECTSTRING=0x18C,CB_SELECTSTRING=0x14D;
    const int LBN_SELCHANGE=1,CBN_SELCHANGE=1;
    delegate bool EnumProc(nint hwnd,nint data);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc callback,nint data);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(nint hwnd,EnumProc callback,nint data);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(nint hwnd,out int pid);
    [DllImport("user32.dll")] static extern nint GetWindow(nint hwnd,uint command);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(nint hwnd);
    [DllImport("user32.dll")] static extern bool IsWindowEnabled(nint hwnd);
    [DllImport("user32.dll")] static extern bool IsChild(nint parent,nint child);
    [DllImport("user32.dll")] static extern nint GetParent(nint hwnd);
    [DllImport("user32.dll")] static extern int GetDlgCtrlID(nint hwnd);
    [DllImport("user32.dll")] static extern int GetWindowLongW(nint hwnd,int index);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetClassNameW(nint hwnd,StringBuilder text,int count);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetWindowTextW(nint hwnd,StringBuilder text,int count);
    [DllImport("user32.dll")] static extern bool PostMessageW(nint hwnd,uint msg,nint w,nint l);
    [DllImport("user32.dll")] static extern nint SendMessageTimeoutW(nint hwnd,uint msg,nint w,nint l,uint flags,uint timeout,out nint result);
}
