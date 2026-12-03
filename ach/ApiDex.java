import com.android.tools.smali.dexlib2.*;
import com.android.tools.smali.dexlib2.iface.*;
import com.android.tools.smali.dexlib2.iface.instruction.*;
import com.android.tools.smali.dexlib2.iface.reference.*;
import com.android.tools.smali.dexlib2.iface.value.StringEncodedValue;
import com.google.gson.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;

/** Read-only index of exact DEX selectors. Uses dexlib2 from the configured REA/JADX jar. */
class ApiDex {
    final Map<String,ClassDef> classes = new HashMap<>();
    final Map<String,Method> methods = new HashMap<>();
    final Map<String,List<Site>> callers = new HashMap<>(), factories = new HashMap<>();
    final Map<String,List<Site>> captures = new HashMap<>();
    final Map<String,String> verbs = new HashMap<>();
    record Site(String method, int pc) {}
    record Route(String method, String verb, String path, Map<Integer,String> named) {}
    static final String HTTP = "GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS";
    static String id(MethodReference m) {
        return m.getDefiningClass()+"->"+m.getName()+"("+String.join("",m.getParameterTypes())+")"+m.getReturnType();
    }
    static Reference ref(Instruction i) {
        return i instanceof ReferenceInstruction x ? x.getReference() : null;
    }
    static int[] regs(Instruction i) {
        if (i instanceof RegisterRangeInstruction r)
            return java.util.stream.IntStream.range(r.getStartRegister(),r.getStartRegister()+r.getRegisterCount()).toArray();
        if (i instanceof FiveRegisterInstruction r)
            return Arrays.copyOf(new int[]{r.getRegisterC(),r.getRegisterD(),r.getRegisterE(),r.getRegisterF(),r.getRegisterG()},r.getRegisterCount());
        if (i instanceof ThreeRegisterInstruction r) return new int[]{r.getRegisterA(),r.getRegisterB(),r.getRegisterC()};
        if (i instanceof TwoRegisterInstruction r) return new int[]{r.getRegisterA(),r.getRegisterB()};
        if (i instanceof OneRegisterInstruction r) return new int[]{r.getRegisterA()};
        return new int[0];
    }
    ApiDex(File file) throws Exception {
        var zip=DexFileFactory.loadDexContainer(file,Opcodes.getDefault());
        var duplicates=new HashSet<String>();
        for (String dex:zip.getDexEntryNames()) {
            if(!dex.matches("classes(?:[0-9]+)?\\.dex")) continue;
            for(var c:zip.getEntry(dex).getDexFile().getClasses())
                if(classes.putIfAbsent(c.getType(),c)!=null) duplicates.add(c.getType());
        }
        duplicates.forEach(classes::remove);
        for(var c:classes.values()) for(var m:c.getMethods()) methods.put(id(m),m);
        var annotated=new HashSet<String>();
        for(var m:methods.values()) if(!m.getAnnotations().isEmpty() && m.getImplementation()==null)
            annotated.add(id(m));
        for(String v:HTTP.split("\\|")) verbs.put("Lretrofit2/http/"+v+";",v);
        for(var m:methods.values()) {
            var body=m.getImplementation();
            if(body==null) continue;
            boolean retrofit=m.getDefiningClass().startsWith("Lretrofit2/");
            String annotation=null, valueType=null;
            int pc=0, end=-1, valuePc=-1;
            String owner=id(m);
            for(var i:body.getInstructions()) {
                var r=ref(i);
                if(i.getOpcode()==Opcode.IPUT_OBJECT && r instanceof FieldReference f && mapType(f.getType())
                   && m.getName().equals("<init>") && m.getDefiningClass().equals(f.getDefiningClass()))
                    captures.computeIfAbsent(f.getDefiningClass()+"->"+f.getName()+":"+f.getType(),k->new ArrayList<>()).add(new Site(owner,pc));
                if (r instanceof MethodReference target) {
                    String selector=id(target);
                    if(annotated.contains(selector) || target.getParameterTypes().stream().anyMatch(ApiDex::mapType))
                        callers.computeIfAbsent(selector,k->new ArrayList<>()).add(new Site(owner,pc));
                }
                if(i.getOpcode()==Opcode.CONST_CLASS && r instanceof TypeReference t) {
                    var c=classes.get(t.getType());
                    if(c!=null && (c.getAccessFlags() & 0x200)!=0)
                        factories.computeIfAbsent(t.getType(),k->new ArrayList<>()).add(new Site(owner,pc));
                }
                // R8-renamed Retrofit annotation: follow its guarded value() into the HTTP verb branch.
                if(retrofit) {
                    if(i.getOpcode()==Opcode.INSTANCE_OF && r instanceof TypeReference t) {
                        annotation=t.getType(); end=-1; valueType=null;
                    } else if(annotation!=null && i.getOpcode()==Opcode.IF_EQZ && end<0) {
                        end=pc+((OffsetInstruction)i).getCodeOffset();
                    } else if(pc<end && r instanceof MethodReference f && f.getDefiningClass().equals(annotation)
                              && f.getName().equals("value") && f.getReturnType().equals("Ljava/lang/String;")) {
                        valueType=annotation; valuePc=pc;
                    } else if(pc<end && valueType!=null && pc-valuePc<=8 && r instanceof StringReference s && s.getString().matches(HTTP))
                        verbs.put(valueType,s.getString());
                }
                pc+=i.getCodeUnits();
            }
        }
        var order=Comparator.comparing(Site::method).thenComparingInt(Site::pc);
        for(var group:List.of(callers,factories,captures)) group.values().forEach(s->s.sort(order));
    }
    static boolean mapType(CharSequence t) {
        return Set.of("Ljava/util/Map;","Ljava/util/HashMap;","Ljava/util/LinkedHashMap;").contains(t.toString());
    }
    static String value(Annotation a) {
        for(var e:a.getElements())
            if(e.getName().equals("value") && e.getValue() instanceof StringEncodedValue s) return s.getValue();
        return "";
    }
    boolean subtype(String type,String target,Set<String> seen) {
        if(type==null || !seen.add(type)) return false;
        if(type.equals(target)) return true;
        var c=classes.get(type);
        if(c==null) return false;
        for(String p:c.getInterfaces()) if(subtype(p,target,seen)) return true;
        return subtype(c.getSuperclass(),target,seen);
    }
    List<Route> routes() {
        var out=new ArrayList<Route>();
        for(var m:methods.values()) for(var a:m.getAnnotations()) {
            String verb=verbs.get(a.getType()), path=value(a);
            if(verb==null || path.isEmpty()) continue;
            var named=new TreeMap<Integer,String>();
            for(int i=0;i<m.getParameters().size();i++)
                for(var p:m.getParameters().get(i).getAnnotations())
                    if(p.getType().matches("Lretrofit2/http/(Query|Field|Path|Part|Header);") && !value(p).isEmpty())
                        named.put(i,value(p));
            out.add(new Route(id(m),verb,path,named));
        }
        out.sort(Comparator.comparing(Route::method));
        return out;
    }
    Object body(Method m) {
        if(m==null || m.getImplementation()==null) return Map.of();
        var body=m.getImplementation();
        var code=new ArrayList<Object>();
        int pc=0;
        for(var i:body.getInstructions()) {
            if(code.size()>=6000) return Map.of();
            var r=ref(i);
            Object operand="";
            if(r instanceof MethodReference t) operand=id(t);
            else if(r instanceof FieldReference f) operand=f.getDefiningClass()+"->"+f.getName()+":"+f.getType();
            else if(r instanceof TypeReference t) operand=t.getType();
            else if(r instanceof StringReference s) operand=s.getString().length()<=1024?s.getString():"";
            else if(i instanceof SwitchPayload s) {
                var targets=new TreeMap<Integer,Integer>();
                for(var e:s.getSwitchElements()) targets.put(e.getKey(),e.getOffset());
                operand=targets;
            } else if(i instanceof OffsetInstruction o) operand=pc+o.getCodeOffset();
            else if(i instanceof NarrowLiteralInstruction n) operand=n.getNarrowLiteral();
            code.add(List.of(pc,i.getOpcode().name,regs(i),operand,i.getOpcode().setsRegister()));
            pc+=i.getCodeUnits();
        }
        return Map.of("code",code,"registers",body.getRegisterCount(),"static",(m.getAccessFlags()&8)!=0);
    }
    Object request(String op,String key) {
        String owner=key.split("->",2)[0];
        var c=classes.get(owner);
        switch(op) {
            case "initialize": return Map.of();
            case "routes": return routes();
            case "callers": return callers.getOrDefault(key,List.of());
            case "factories": return factories.getOrDefault(key,List.of());
            case "captures": return captures.getOrDefault(key,List.of());
            case "body": return body(methods.get(key));
            case "field":
                if(c!=null) for(var f:c.getFields())
                    if((owner+"->"+f.getName()+":"+f.getType()).equals(key) && f.getInitialValue() instanceof StringEncodedValue s)
                        return s.getValue();
                return "";
            case "impl":
                var found=new TreeSet<String>();
                String sig=key.substring(owner.length());
                for(var impl:classes.values()) {
                    if((impl.getAccessFlags() & 0x600)!=0 || !subtype(impl.getType(),owner,new HashSet<>())) continue;
                    var cur=impl;
                    while(cur!=null) {
                        var m=methods.get(cur.getType()+sig);
                        if(m!=null && m.getImplementation()!=null) {found.add(id(m));break;}
                        cur=classes.get(cur.getSuperclass());
                    }
                    if(found.size()>16) break;
                }
                return found;
            default: throw new IllegalArgumentException(op);
        }
    }
    public static void main(String[] args) throws Exception {
        var index=new ApiDex(new File(args[0]));
        var gson=new Gson();
        var in=new BufferedReader(new InputStreamReader(System.in,StandardCharsets.UTF_8));
        var out=new PrintWriter(new OutputStreamWriter(System.out,StandardCharsets.UTF_8),true);
        for(String line;(line=in.readLine())!=null;) {
            var msg=JsonParser.parseString(line).getAsJsonObject();
            if(!msg.has("id")) continue;
            var p=msg.getAsJsonObject("params");
            Object result=index.request(msg.get("method").getAsString(),p.has("key")?p.get("key").getAsString():"");
            out.println(gson.toJson(Map.of("jsonrpc","2.0","id",msg.get("id"),"result",result)));
        }
    }
}
