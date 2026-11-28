import 'dart:async';
import 'package:flutter/material.dart';
import 'package:webview_flutter/webview_flutter.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() => runApp(const FarmBot());
class FarmBot extends StatelessWidget {
  const FarmBot({super.key});
  @override Widget build(BuildContext context) => MaterialApp(debugShowCheckedModeBanner:false,title:'FarmBot 5',theme:ThemeData(brightness:Brightness.dark,colorSchemeSeed:const Color(0xff9365ee),useMaterial3:true),home:const Connection());
}
class Connection extends StatefulWidget {const Connection({super.key});@override State<Connection> createState()=>_ConnectionState();}
class _ConnectionState extends State<Connection> with WidgetsBindingObserver {
  final address=TextEditingController(); WebViewController? controller; Uri? endpoint; Timer? retry; bool loading=false,failed=false; String error='';
  @override void initState(){super.initState();WidgetsBinding.instance.addObserver(this);restore();}
  Future<void> restore() async {final p=await SharedPreferences.getInstance();final old=p.getString('endpoint');if(!mounted)return;if(old!=null){address.text=old;connect();}}
  Future<void> connect() async {
    final uri=Uri.tryParse(address.text.trim());if(uri==null||uri.scheme!='https'||uri.host.isEmpty||uri.userInfo.isNotEmpty||uri.hasQuery||uri.hasFragment||!(uri.path.isEmpty||uri.path=='/')){setState(()=>error='Enter the private HTTPS address of your PC.');return;}
    retry?.cancel();endpoint=uri;final p=await SharedPreferences.getInstance();await p.setString('endpoint',uri.toString());if(!mounted)return;
    final c=WebViewController()..setJavaScriptMode(JavaScriptMode.unrestricted)..setBackgroundColor(const Color(0xff100e17))..setNavigationDelegate(NavigationDelegate(onPageStarted:(_){if(mounted)setState(()=>loading=true);},onPageFinished:(_){if(mounted)setState(()=>loading=false);},onWebResourceError:(e){if(e.isForMainFrame!=false&&mounted){setState((){failed=true;loading=false;error=e.description;});schedule();}},onNavigationRequest:(r){final u=Uri.tryParse(r.url);return u!=null&&u.origin==uri.origin?NavigationDecision.navigate:NavigationDecision.prevent;}));
    setState((){controller=c;failed=false;error='';loading=true;});await c.loadRequest(uri);
  }
  void schedule(){retry?.cancel();retry=Timer(const Duration(seconds:8),()=>reload());}
  Future<void> reload() async {if(!mounted||controller==null)return;setState((){failed=false;loading=true;});await controller!.loadRequest(endpoint!);}
  @override void didChangeAppLifecycleState(AppLifecycleState state){if(state==AppLifecycleState.resumed&&failed)reload();}
  @override void dispose(){retry?.cancel();address.dispose();WidgetsBinding.instance.removeObserver(this);super.dispose();}
  @override Widget build(BuildContext context)=>Scaffold(appBar:AppBar(title:const Text('FarmBot 5'),actions:[if(controller!=null)IconButton(onPressed:reload,icon:const Icon(Icons.refresh)),if(controller!=null)IconButton(onPressed:(){retry?.cancel();setState((){controller=null;failed=false;});},icon:const Icon(Icons.settings))]),body:SafeArea(child:controller==null?Padding(padding:const EdgeInsets.all(24),child:Column(crossAxisAlignment:CrossAxisAlignment.stretch,children:[const Text('Connect to your PC',style:TextStyle(fontSize:26,fontWeight:FontWeight.bold)),const SizedBox(height:12),const Text('Use your private Tailscale HTTPS address. Both devices must be connected to your tailnet.'),const SizedBox(height:20),TextField(controller:address,keyboardType:TextInputType.url,decoration:const InputDecoration(labelText:'PC HTTPS address',border:OutlineInputBorder())),const SizedBox(height:12),FilledButton(onPressed:connect,child:const Text('Connect')),if(error.isNotEmpty)Text(error)])):Stack(children:[WebViewWidget(controller:controller!),if(loading)const LinearProgressIndicator(),if(failed)Center(child:Card(child:Padding(padding:const EdgeInsets.all(20),child:Column(mainAxisSize:MainAxisSize.min,children:[const Text('PC unavailable'),Text(error),const Text('Retrying automatically…'),FilledButton(onPressed:reload,child:const Text('Retry now'))]))))])));
}
