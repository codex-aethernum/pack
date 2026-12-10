import java.io.*;
import java.nio.channels.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;

/** One-time adoption: updates hooks only; never creates accounts or profiles. */
public final class InstallUpdater {
    public static void main(String[] args) {
        try {
            if (args.length != 2) throw new IOException("Укажи существующий каталог minecraft и папку комплекта обновления.");
            install(Path.of(args[0]).toRealPath(), Path.of(args[1]).toRealPath());
            System.out.println("Codex Aethernum: обновление подключено к существующему профилю. Запускай игру прежним ярлыком.");
        } catch (Exception ex) {
            System.err.println("Codex Aethernum: " + ex.getMessage());
            System.err.println("Подключение не завершено. Закрой игру и Prism и повтори этот установщик. До сообщения об успехе автоматическое обновление не считается подключённым.");
            System.exit(1);
        }
    }

    static void install(Path game, Path payload) throws Exception {
        Path instance = game.getParent(), cfg = safe(instance.resolve("instance.cfg"));
        if (!Files.isDirectory(game.resolve("mods")) || !Files.isRegularFile(cfg))
            throw new IOException("Это не существующий профиль сборки: instance.cfg или mods отсутствует.");
        for (String part : List.of(".aethernum", ".aethernum/updater.jar", ".aethernum/installer.jar", ".aethernum/updater.properties", ".aethernum/baseline.tsv", ".aethernum/update.lock"))
            safe(game.resolve(part));
        assertClosed(game, instance.getParent().getParent());
        Path home = game.resolve(".aethernum"); Files.createDirectories(home);
        try (FileChannel channel = FileChannel.open(home.resolve("update.lock"), StandardOpenOption.CREATE, StandardOpenOption.WRITE, LinkOption.NOFOLLOW_LINKS);
             FileLock held = channel.tryLock()) {
            if (held == null) throw new IOException("Игра или обновление уже работает; дождись выхода.");
            recoverPending(game);
            Properties p = new Properties();
            p.load(new StringReader(new String(bounded(payload.resolve("updater.properties"), 65536), StandardCharsets.UTF_8)));
            String expected = p.getProperty("installer.sha256", "");
            if (!expected.matches("[a-f0-9]{64}") || !hash(bounded(payload.resolve("installer.jar"), limit("installer.jar"))).equals(expected))
                throw new IOException("Повреждён комплект установщика packwiz.");
            String url = p.getProperty("base.url", "");
            if (!url.startsWith("https://") && !url.startsWith("http://127.0.0.1:"))
                throw new IOException("Нужен проверенный домашний HTTPS-адрес обновления.");
            for (String name : List.of("updater.jar", "baseline.tsv"))
                if (!Files.isRegularFile(payload.resolve(name), LinkOption.NOFOLLOW_LINKS)) throw new IOException("Неполный комплект обновления.");
            byte[] old = bounded(cfg, limit("instance.cfg"));
            if (old.length > 1024*1024 || (old.length>1 && (old[0]&255)==255 && (old[1]&255)==254))
                throw new IOException("Неподдерживаемый формат instance.cfg; исходный файл сохранён.");
            String text = new String(old, StandardCharsets.UTF_8);
            String newline = text.contains("\r\n") ? "\r\n" : "\n";
            String pre = "\"$INST_JAVA\" -jar \"$INST_MC_DIR/.aethernum/updater.jar\" sync";
            String wrapper = "\"$INST_JAVA\" -jar \"$INST_MC_DIR/.aethernum/updater.jar\" run";
            Map<String,String> current = general(text);
            String priorPre = current.getOrDefault("PreLaunchCommand", "");
            if (!priorPre.isBlank() && !priorPre.equals(pre)) throw new IOException("Есть личная команда перед запуском. Она сохранена; требуется объединить её с обновлением.");
            String priorWrap = current.getOrDefault("WrapperCommand", "");
            if (!priorWrap.isBlank() && !priorWrap.equals(wrapper) && !knownWrapper(priorWrap))
                throw new IOException("Есть личная обёртка запуска. Она сохранена; требуется проверить её совместимость.");
            Map<String,String> changes = new LinkedHashMap<>();
            changes.put("OverrideCommands", "true"); changes.put("PreLaunchCommand", pre); changes.put("WrapperCommand", wrapper);
            List<String> lines = new ArrayList<>(Arrays.asList(text.split("\\r?\\n", -1)));
            boolean inGeneral = false; Set<String> written = new HashSet<>(); int insertAt = -1;
            for (int i=0;i<lines.size();i++) {
                String line=lines.get(i);
                if (line.startsWith("[") && line.endsWith("]")) {
                    if (inGeneral) insertAt=i;
                    inGeneral=line.equals("[General]");
                    continue;
                }
                if (!inGeneral) continue;
                insertAt=i+1;
                int equals=line.indexOf('=');
                if (equals<0) continue;
                String key=line.substring(0,equals);
                if (changes.containsKey(key)) {
                    if (!written.add(key)) throw new IOException("Повторяющийся параметр запуска в instance.cfg.");
                    lines.set(i,key+"="+encode(changes.get(key)));
                }
            }
            if (insertAt<0) throw new IOException("В instance.cfg нет раздела General.");
            for (Map.Entry<String,String> entry:changes.entrySet())
                if (!written.contains(entry.getKey())) lines.add(insertAt++,entry.getKey()+"="+encode(entry.getValue()));
            byte[] next=String.join(newline,lines).getBytes(StandardCharsets.UTF_8);
            LinkedHashMap<String,byte[]> nextFiles = new LinkedHashMap<>();
            // updater.jar goes first: after every possible interruption the installed
            // entry point can recover this journal before reading any mixed config.
            for (String name : PAYLOAD) nextFiles.put(name, bounded(payload.resolve(name), limit(name)));
            Properties captured = new Properties();
            captured.load(new StringReader(new String(nextFiles.get("updater.properties"), StandardCharsets.UTF_8)));
            if (!captured.equals(p) || !hash(nextFiles.get("installer.jar")).equals(expected))
                throw new IOException("Комплект изменился во время подготовки. Профиль сохранён.");
            nextFiles.put("instance.cfg", next);
            activate(game, old, nextFiles);

        }
    }

    private static final List<String> PAYLOAD = List.of("updater.jar", "installer.jar", "updater.properties", "baseline.tsv");
    private static final List<String> FILES = List.of("updater.jar", "installer.jar", "updater.properties", "baseline.tsv", "instance.cfg");

    private static Path target(Path game, String name) throws IOException {
        return safe(name.equals("instance.cfg") ? game.getParent().resolve(name) : game.resolve(".aethernum").resolve(name));
    }
    private static Path safe(Path file) throws IOException {
        for (Path cursor = file.toAbsolutePath(); cursor != null; cursor = cursor.getParent()) {
            if (Files.exists(cursor, LinkOption.NOFOLLOW_LINKS)) {
                var attrs = Files.readAttributes(cursor, java.nio.file.attribute.BasicFileAttributes.class, LinkOption.NOFOLLOW_LINKS);
                if (attrs.isSymbolicLink() || attrs.isOther()) throw new IOException("Ссылка или специальный объект вместо файлов установки.");
            }
        }
        return file;
    }
    private static int limit(String name) {
        return name.equals("instance.cfg") ? 1024*1024 : name.equals("updater.properties") ? 65536
            : name.equals("baseline.tsv") ? 2*1024*1024 : 256*1024*1024;
    }
    private static byte[] bounded(Path file, int maximum) throws IOException {
        safe(file);
        if (!Files.isRegularFile(file, LinkOption.NOFOLLOW_LINKS) || Files.size(file) > maximum)
            throw new IOException("Служебный файл установки отсутствует или слишком велик.");
        try (InputStream input = Files.newInputStream(file)) {
            byte[] data = input.readNBytes(maximum + 1);
            if (data.length > maximum) throw new IOException("Служебный файл установки слишком велик.");
            return data;
        }
    }
    private static String hash(byte[] bytes) throws Exception {
        return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
    }
    private static boolean matches(Path file, String expected) throws Exception {
        safe(file);
        return Files.isRegularFile(file, LinkOption.NOFOLLOW_LINKS) && hash(file).equals(expected);
    }
    private static void properties(Path file, Properties properties) throws IOException {
        StringWriter writer = new StringWriter(); properties.store(writer, "Recoverable profile installation");
        atomic(file, writer.toString().getBytes(StandardCharsets.UTF_8));
    }
    private static void forceDirectory(Path directory) throws IOException {
        try (FileChannel channel = FileChannel.open(directory, StandardOpenOption.READ)) { channel.force(true); }
        catch (AccessDeniedException | UnsupportedOperationException ignored) { /* Windows directory fsync unavailable. */ }
    }
    private static void move(Path source, Path destination) throws IOException {
        Files.move(source, destination, StandardCopyOption.ATOMIC_MOVE);
        forceDirectory(source.getParent()); forceDirectory(destination.getParent());
    }
    private static void archive(Path home, Path pending) throws IOException {
        move(pending, home.resolve("installation-backup-" + System.currentTimeMillis() + "-" + UUID.randomUUID()));
    }
    private static void activate(Path game, byte[] cfgBefore, LinkedHashMap<String,byte[]> next) throws Exception {
        Path home = game.resolve(".aethernum"), pending = safe(home.resolve("installation-pending"));
        if (Files.exists(pending, LinkOption.NOFOLLOW_LINKS)) throw new IOException("Сначала требуется восстановить подключение обновлений.");
        Path preparing = home.resolve("installation-preparing-" + UUID.randomUUID());
        Files.createDirectory(preparing); Files.createDirectory(preparing.resolve("next"));
        Properties journal = new Properties(); journal.setProperty("format.version", "1");
        for (String name : FILES) {
            Path live = target(game, name);
            boolean existed = Files.exists(live, LinkOption.NOFOLLOW_LINKS);
            journal.setProperty(name + ".existed", Boolean.toString(existed));
            if (existed) {
                byte[] before = bounded(live, limit(name));
                if (name.equals("instance.cfg") && !Arrays.equals(before, cfgBefore))
                    throw new IOException("Настройки профиля изменились во время установки. Они сохранены.");
                atomic(preparing.resolve(name), before);
                journal.setProperty(name + ".before", hash(before));
            } else journal.setProperty(name + ".before", "-");
            atomic(preparing.resolve("next").resolve(name), next.get(name));
            journal.setProperty(name + ".after", hash(next.get(name)));
        }
        properties(preparing.resolve("journal.properties"), journal);
        forceDirectory(preparing.resolve("next")); forceDirectory(preparing);
        move(preparing, pending); // durable complete preimages precede every live replacement
        try {
            int written = 0;
            for (String name : FILES) {
                Path live = target(game, name);
                if (Boolean.parseBoolean(journal.getProperty(name + ".existed"))
                        ? !matches(live, journal.getProperty(name + ".before"))
                        : Files.exists(live, LinkOption.NOFOLLOW_LINKS))
                    throw new IOException("Файл профиля изменился во время подключения. Новые личные данные сохранены.");
                atomic(live, next.get(name));
                if (Integer.getInteger("aethernum.test.installCrashAfterWrites", -1) == ++written)
                    Runtime.getRuntime().halt(88);
            }
            // Commit only after validating the complete payload and the new hooks.
            for (String name : FILES)
                if (!matches(target(game, name), journal.getProperty(name + ".after")))
                    throw new IOException("Файлы подключения изменились перед завершением установки.");
            atomic(pending.resolve("COMMITTED"), "1".getBytes(StandardCharsets.US_ASCII));
        } catch (Exception error) {
            recoverPending(game); throw error;
        }
        archive(home, pending);
    }

    /** Caller holds update.lock; invoked by both installer and the normal jar entry. */
    static void recoverPending(Path game) throws Exception {
        Path home = safe(game.resolve(".aethernum")), pending = safe(home.resolve("installation-pending"));
        if (!Files.exists(pending, LinkOption.NOFOLLOW_LINKS)) return;
        Properties journal = new Properties();
        journal.load(new StringReader(new String(bounded(pending.resolve("journal.properties"), 65536), StandardCharsets.UTF_8)));
        if (!"1".equals(journal.getProperty("format.version"))) throw new IOException("Повреждён журнал подключения обновлений.");
        boolean committed = Files.exists(safe(pending.resolve("COMMITTED")), LinkOption.NOFOLLOW_LINKS);
        if (committed && !Arrays.equals(bounded(pending.resolve("COMMITTED"), 16), new byte[]{'1'}))
            throw new IOException("Повреждён признак завершённой установки.");
        // Preflight ALL backups, new bytes and live files before making any change.
        for (String name : FILES) {
            String flag = journal.getProperty(name + ".existed", ""), before = journal.getProperty(name + ".before", ""), after = journal.getProperty(name + ".after", "");
            boolean existed = flag.equals("true");
            if (!Set.of("true", "false").contains(flag) || !after.matches("[a-f0-9]{64}")
                    || (existed ? !before.matches("[a-f0-9]{64}") : !before.equals("-")))
                throw new IOException("Повреждены сведения журнала подключения.");
            if (existed && !matches(pending.resolve(name), before))
                throw new IOException("Резервная копия подключения повреждена. Все файлы сохранены.");
            if (!matches(pending.resolve("next").resolve(name), after))
                throw new IOException("Подготовленные файлы подключения повреждены. Все файлы сохранены.");
            Path live = target(game, name);
            boolean present = Files.exists(live, LinkOption.NOFOLLOW_LINKS);
            if (present ? !(matches(live, after) || (!committed && existed && matches(live, before))) : existed || committed)
                throw new IOException("После прерывания изменён файл профиля. Он сохранён; требуется проверка перед восстановлением.");
        }
        if (!committed) {
            List<String> reverse = new ArrayList<>(FILES); Collections.reverse(reverse);
            for (String name : reverse) {
                Path live = target(game, name);
                String before = journal.getProperty(name + ".before"), after = journal.getProperty(name + ".after");
                // Recheck immediately too: never intentionally overwrite a later personal edit.
                boolean present = Files.exists(live, LinkOption.NOFOLLOW_LINKS);
                if ((!present && Boolean.parseBoolean(journal.getProperty(name + ".existed")))
                        || (present && !matches(live, before) && !matches(live, after)))
                    throw new IOException("Файл изменился во время восстановления. Журнал и данные сохранены.");
                if (Boolean.parseBoolean(journal.getProperty(name + ".existed")))
                    atomic(live, bounded(pending.resolve(name), limit(name)));
                else { Files.deleteIfExists(live); forceDirectory(live.getParent()); }
            }
        }
        archive(home, pending);
    }

    private static void assertClosed(Path game, Path prism) throws IOException {
        String root=game.toString().replace('\\','/').toLowerCase(Locale.ROOT);
        String inst=game.getParent().toString().replace('\\','/').toLowerCase(Locale.ROOT);
        String profile=prism.toString().replace('\\','/').toLowerCase(Locale.ROOT);
        long self=ProcessHandle.current().pid();
        boolean found=ProcessHandle.allProcesses().anyMatch(process -> {
            if (process.pid()==self) return false;
            String command=process.info().command().orElse("").toLowerCase(Locale.ROOT);
            String[] args=process.info().arguments().orElse(new String[0]);
            for (String value:args) {
                String s=value.replace('\\','/').toLowerCase(Locale.ROOT);
                if (command.contains("prism") && (s.equals(profile)||s.contains(profile+"/"))) return true;
                if (command.contains("java") && (s.equals(root)||s.contains(inst+"/natives")||s.contains(inst+"/bin/"))) return true;
            }
            return false;
        });
        if (found) throw new IOException("Сначала закрой Minecraft и семейный Prism. Остальные программы закрывать не нужно.");
    }
    private static boolean knownWrapper(String text) {
        if (text.equals("env -u LD_LIBRARY_PATH -u LD_PRELOAD -u QT_PLUGIN_PATH -u QT_QPA_PLATFORM_PLUGIN_PATH")) return true;
        String s=text.replace("\"", "");
        if (!s.endsWith("/java-wrapper.sh") && !s.endsWith("/linux-java-wrapper.sh")) return false;
        try {
            List<String> commands=Files.readAllLines(Path.of(s)).stream().map(String::strip)
                .filter(line -> !line.isEmpty() && !line.startsWith("#")).toList();
            return commands.equals(List.of("unset LD_LIBRARY_PATH LD_PRELOAD QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH", "exec \"$@\""));
        }
        catch (IOException|InvalidPathException ex) { return false; }
    }
    private static Map<String,String> general(String text) {
        Map<String,String> result=new HashMap<>(); boolean section=false;
        for (String line:text.split("\\r?\\n")) {
            if (line.startsWith("[")&&line.endsWith("]")) {section=line.equals("[General]");continue;}
            int n=line.indexOf('=');if (section&&n>=0) result.put(line.substring(0,n),decode(line.substring(n+1)));
        }
        return result;
    }
    private static String encode(String text) { return "\""+text.replace("\\","\\\\").replace("\"","\\\"")+"\""; }
    private static String decode(String text) {
        if (text.startsWith("\"")&&text.endsWith("\"")) text=text.substring(1,text.length()-1);
        StringBuilder out=new StringBuilder(); boolean escape=false;
        for (char c:text.toCharArray()) {if (escape) {out.append(c);escape=false;} else if(c=='\\') escape=true;else out.append(c);}
        if (escape)out.append('\\');return out.toString();
    }
    private static String hash(Path file) throws Exception {
        MessageDigest d=MessageDigest.getInstance("SHA-256");
        try(InputStream s=Files.newInputStream(file)){byte[] b=new byte[65536];int n;while((n=s.read(b))>=0)d.update(b,0,n);}
        return HexFormat.of().formatHex(d.digest());
    }
    private static void atomic(Path target, byte[] bytes) throws IOException {
        Path temp=Files.createTempFile(target.getParent(), ".install-", ".partial");
        try { Files.write(temp,bytes);try(FileChannel c=FileChannel.open(temp,StandardOpenOption.WRITE)){c.force(true);}
              Files.move(temp,target,StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING); forceDirectory(target.getParent()); }
        finally { Files.deleteIfExists(temp); }
    }
}
