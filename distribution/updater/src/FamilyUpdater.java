import java.io.*;
import java.net.URI;
import java.net.http.*;
import java.nio.ByteBuffer;
import java.nio.channels.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.nio.file.attribute.BasicFileAttributes;
import java.security.MessageDigest;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.Flow;
import java.util.regex.Pattern;

/** Java 21 / Prism transaction boundary around the pinned packwiz installer. */
public final class FamilyUpdater {
    private static final long MAX_FILE = 512L * 1024 * 1024;
    private static final long MAX_TOTAL = 8L * 1024 * 1024 * 1024;
    private static final int MAX_MANIFEST = 2 * 1024 * 1024;
    private static final int MAX_STATE = 8 * 1024 * 1024;
    private static final Pattern SHA = Pattern.compile("[a-f0-9]{64}");
    private static final Pattern REVISION = Pattern.compile("[a-f0-9]{40}");
    private static final Set<String> PRIVATE_ROOTS = Set.of("saves", "screenshots", "blueprints", "schematics",
        "maps", "xaeroworldmap", "xaerowaypoints", "journeymap", "voxelmap", "accounts", "logs", "backups");
    private static final Set<String> WINDOWS_DEVICES = Set.of("con", "prn", "aux", "nul", "com1", "com2", "com3",
        "com4", "com5", "com6", "com7", "com8", "com9", "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6",
        "lpt7", "lpt8", "lpt9");
    private final Path game, home;
    private final Properties config;
    private final URI base;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(8))
        .followRedirects(HttpClient.Redirect.NEVER).build();

    private record Entry(String path, long size, String hash, String mode) {
        String wire() { return (mode.equals("managed") ? "managed/" : "defaults/") + path; }
        String row() { return path + "\t" + size + "\t" + hash + "\t" + mode; }
    }
    private record Pointer(String revision, String packHash, String filesHash) {}
    private record Installed(Properties properties, LinkedHashMap<String, Entry> entries, Set<String> defaults) {}
    private record Change(String path, boolean existed, String beforeHash, String afterHash, String mode) {}

    public static void main(String[] args) {
        int result = 1;
        try {
            if (args.length == 0) throw new IOException("Нужен режим sync, run, recover или status.");
            String root = System.getenv("INST_MC_DIR");
            Path game = Path.of(root == null || root.isBlank() ? "." : root).toRealPath();
            Path home = checkedPath(game, ".aethernum");
            Files.createDirectories(home);
            try (FileChannel channel = FileChannel.open(checkedPath(home, "update.lock"),
                    StandardOpenOption.CREATE, StandardOpenOption.WRITE, LinkOption.NOFOLLOW_LINKS)) {
                FileLock lock;
                try { lock = channel.tryLock(); }
                catch (OverlappingFileLockException ex) { lock = null; }
                if (lock == null) throw new IOException("Этот профиль уже запущен или обновляется. Сначала закрой игру.");
                try (FileLock held = lock) {
                    assertNoGame(game);
                    InstallUpdater.recoverPending(game);
                    FamilyUpdater updater = new FamilyUpdater(game);
                    switch (args[0]) {
                        case "sync" -> { updater.assertNoGame(); updater.recover(); updater.sync(); result = 0; }
                        case "recover" -> { updater.assertNoGame(); updater.recover(); result = 0; }
                        case "status" -> { updater.status(); result = 0; }
                        case "run" -> result = updater.run(Arrays.copyOfRange(args, 1, args.length));
                        default -> throw new IOException("Неизвестный режим обновления.");
                    }
                }
            }
        } catch (Exception ex) {
            // Never print game arguments, process command lines or credentials.
            System.err.println("Codex Aethernum: " + Objects.toString(ex.getMessage(), "Проверка обновления не завершена."));
            System.err.println("Minecraft не запущен. Личные данные сохранены; повтори запуск после устранения ошибки.");
        }
        System.exit(result);
    }

    private FamilyUpdater(Path game) throws IOException {
        this.game = game;
        this.home = game.resolve(".aethernum");
        checkedPath(game, ".aethernum");
        Files.createDirectories(home);
        this.config = readProperties(checkedPath(home, "updater.properties"), 65536);
        this.base = checkedBase(config.getProperty("base.url", ""));
        if (!SHA.matcher(config.getProperty("installer.sha256", "")).matches())
            throw new IOException("Не закреплена контрольная сумма установщика packwiz.");
    }

    private static boolean privateIpv4(String host) {
        String[] parts = host.split("\\.", -1);
        if (parts.length != 4) return false;
        int[] octets = new int[4];
        for (int i = 0; i < 4; i++) {
            if (!parts[i].matches("[0-9]{1,3}")) return false;
            octets[i] = Integer.parseInt(parts[i]);
            if (octets[i] > 255 || !parts[i].equals(Integer.toString(octets[i]))) return false;
        }
        return octets[0] == 10 || (octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31)
            || (octets[0] == 192 && octets[1] == 168);
    }

    private URI checkedBase(String text) throws IOException {
        try {
            URI u = URI.create(text.endsWith("/") ? text : text + "/");
            if (u.getHost() == null || u.getUserInfo() != null || u.getQuery() != null || u.getFragment() != null)
                throw new IllegalArgumentException();
            boolean loopback = Set.of("localhost", "127.0.0.1", "[::1]", "::1").contains(u.getHost());
            String lanHost = config.getProperty("lan.http.host", "");
            boolean lan = Boolean.parseBoolean(config.getProperty("allow.lan.http", "false"))
                && u.getHost().equals(lanHost) && privateIpv4(lanHost);
            if (!u.getScheme().equals("https") && !(u.getScheme().equals("http") && (loopback || lan)))
                throw new IllegalArgumentException();
            return u;
        } catch (IllegalArgumentException ex) { throw new IOException("Неверный адрес домашнего сервера обновлений."); }
    }

    /** Complete-body deadline: ofInputStream only times out receipt of headers. */
    private byte[] get(URI uri, int maximum) throws IOException, InterruptedException {
        long milliseconds = Math.max(100, Math.min(25000,
            Long.getLong("aethernum.test.httpTimeoutMillis", 25000L)));
        CompletableFuture<HttpResponse<byte[]>> pending = http.sendAsync(
            HttpRequest.newBuilder(uri).timeout(Duration.ofMillis(milliseconds)).GET().build(),
            info -> new BoundedBody(maximum));
        try {
            HttpResponse<byte[]> response = pending.get(milliseconds, TimeUnit.MILLISECONDS);
            if (response.statusCode() != 200)
                throw new IOException("Сервер обновлений не выдал проверенный выпуск (HTTP " + response.statusCode() + ").");
            return response.body();
        } catch (TimeoutException | ExecutionException ex) {
            throw new IOException("Сервер обновлений недоступен или не завершил загрузку вовремя. Установленный комплект не изменён.");
        } finally {
            // Cancellation propagates to the HTTP exchange, including a stalled body.
            if (!pending.isDone()) pending.cancel(true);
        }
    }

    private static final class BoundedBody implements HttpResponse.BodySubscriber<byte[]> {
        private final int maximum;
        private final ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        private final CompletableFuture<byte[]> result = new CompletableFuture<>();
        private Flow.Subscription subscription;
        BoundedBody(int maximum) { this.maximum = maximum; }
        public CompletionStage<byte[]> getBody() { return result; }
        public void onSubscribe(Flow.Subscription value) {
            subscription = value;
            if (result.isDone()) value.cancel(); else value.request(1);
        }
        public void onNext(List<ByteBuffer> buffers) {
            for (ByteBuffer buffer : buffers) {
                if (buffer.remaining() > maximum - bytes.size()) {
                    subscription.cancel();
                    result.completeExceptionally(new IOException("Слишком большой служебный файл обновления."));
                    return;
                }
                byte[] chunk = new byte[buffer.remaining()]; buffer.get(chunk);
                bytes.writeBytes(chunk);
            }
            subscription.request(1);
        }
        public void onError(Throwable error) { result.completeExceptionally(error); }
        public void onComplete() { result.complete(bytes.toByteArray()); }
    }

    private Pointer pointer() throws IOException, InterruptedException {
        Properties p = parseProperties(get(base.resolve("current.properties"), 65536));
        if (p.containsKey("status") && !"ready".equals(p.getProperty("status")))
            throw new IOException("Семейный сервер ещё проверяет выпуск. Подожди завершения обновления и повтори запуск.");
        if (!"1".equals(p.getProperty("format.version")) || !REVISION.matcher(p.getProperty("release", "")).matches()
                || !SHA.matcher(p.getProperty("pack.sha256", "")).matches()
                || !SHA.matcher(p.getProperty("files.sha256", "")).matches())
            throw new IOException("Указатель семейного выпуска повреждён или имеет неподдерживаемый формат.");
        return new Pointer(p.getProperty("release"), p.getProperty("pack.sha256"), p.getProperty("files.sha256"));
    }

    private void sync() throws Exception {
        Pointer target = pointer(); // Pin one accepted server release for this transaction.
        Installed old = loadInstalled();
        if (old != null && same(old.properties, target) && liveMatches(old.entries)) {
            rejectUnknownJars(old.entries);
            System.out.println("Codex Aethernum: установлен принятый сервером выпуск; изменений нет.");
            return;
        }
        URI release = base.resolve("releases/" + target.revision + "/");
        byte[] manifest = get(release.resolve("files.tsv"), MAX_MANIFEST);
        verifyBytes(manifest, target.filesHash, "описания состава");
        LinkedHashMap<String, Entry> desired = parseManifest(manifest);
        if (desired.values().stream().noneMatch(e -> e.mode.equals("managed") && e.path.startsWith("mods/")))
            throw new IOException("Выпуск не содержит клиентских модов.");
        byte[] pack = get(release.resolve("pack.toml"), 65536);
        verifyBytes(pack, target.packHash, "pack.toml");
        if (old == null) old = adopt(desired);
        rejectUnknownJars(union(old.entries, desired));
        checkNewOwnership(old.entries, desired);
        Path installer = checkedPath(home, "installer.jar");
        if (!matches(installer, -1, config.getProperty("installer.sha256")))
            throw new IOException("Установщик packwiz повреждён. Нужен проверенный однократный комплект подключения.");
        Path stages = checkedPath(home, "staging");
        Files.createDirectories(stages);
        Path stage = stages.resolve(target.revision + "-" + UUID.randomUUID());
        Files.createDirectory(stage);
        try {
            seed(stage, desired);
            Path tmp = stage.resolve("temporary"), dummy = stage.resolve("isolated-launcher");
            Files.createDirectories(tmp); Files.createDirectories(dummy);
            List<String> command = List.of(javaExecutable().toString(), "-Djava.io.tmpdir=" + tmp,
                "-cp", installer.toString(), "link.infra.packwiz.installer.Main", "-g", "--side", "client",
                "--pack-folder", stage.toString(), "--multimc-folder", dummy.toString(), release.resolve("pack.toml").toString());
            Process process = new ProcessBuilder(command).directory(stage.toFile()).inheritIO().start();
            Thread installerShutdown = new Thread(process::destroyForcibly, "aethernum-installer-shutdown");
            Runtime.getRuntime().addShutdownHook(installerShutdown);
            try {
                if (!process.waitFor(15, TimeUnit.MINUTES))
                    throw new IOException("Загрузка заняла слишком долго. Повтори запуск: проверенные файлы останутся в кеше.");
                if (process.exitValue() != 0) throw new IOException("packwiz не завершил загрузку. Действующий комплект не заменён.");
            } finally {
                if (process.isAlive()) { process.destroyForcibly(); process.waitFor(); }
                Runtime.getRuntime().removeShutdownHook(installerShutdown);
            }
            verifyStage(stage, desired);
            harvest(stage, desired);
            activate(stage, target, manifest, old, desired);
            System.out.println("Codex Aethernum: проверенный семейный выпуск установлен.");
        } finally {
            try { harvest(stage, desired); } catch (IOException ignored) { /* Cache is an optimization, never authority. */ }
            deleteTree(stage);
        }
    }

    private Installed adopt(LinkedHashMap<String, Entry> desired) throws IOException {
        LinkedHashMap<String, Entry> baseline = parseManifest(readFile(checkedPath(home, "baseline.tsv"), MAX_MANIFEST));
        LinkedHashMap<String, Entry> owned = new LinkedHashMap<>();
        for (Entry entry : baseline.values()) {
            Path path = checkedPath(game, entry.path);
            if (!entry.mode.equals("managed") || !Files.exists(path, LinkOption.NOFOLLOW_LINKS)) continue;
            if (!matches(path, entry.size, entry.hash))
                throw new IOException("Исходный управляемый файл изменён: " + entry.path + ". Он сохранён; требуется проверка перед подключением.");
            owned.put(entry.path, entry);
        }
        // A byte-identical file from the new accepted release can be adopted too.
        for (Entry entry : desired.values())
            if (entry.mode.equals("managed") && !owned.containsKey(entry.path)
                    && matches(checkedPath(game, entry.path), entry.size, entry.hash)) owned.put(entry.path, entry);
        rejectUnknownJars(owned);
        System.out.println("Codex Aethernum: исходный состав существующего профиля проверен; аккаунты и настройки не заменяются.");
        return new Installed(new Properties(), owned, new HashSet<>());
    }

    private void checkNewOwnership(Map<String, Entry> old, Map<String, Entry> desired) throws IOException {
        for (Entry entry : desired.values()) {
            if (!entry.mode.equals("managed")) continue;
            Entry before = old.get(entry.path);
            Path live = checkedPath(game, entry.path);
            if (Files.exists(live, LinkOption.NOFOLLOW_LINKS) && (before == null || !before.mode.equals("managed"))
                    && !matches(live, entry.size, entry.hash))
                throw new IOException("Нельзя автоматически присвоить личный файл: " + entry.path + ". Он сохранён.");
        }
    }

    private void seed(Path stage, Map<String, Entry> desired) throws IOException {
        Path cache = checkedPath(home, "cache"); Files.createDirectories(cache);
        for (Entry entry : desired.values()) {
            Path target = checkedPath(stage, entry.wire());
            Path local = checkedPath(game, entry.path), cached = checkedPath(cache, entry.hash);
            Path source = matches(local, entry.size, entry.hash) ? local
                : matches(cached, entry.size, entry.hash) ? cached : null;
            if (source != null) { Files.createDirectories(target.getParent()); Files.copy(source, target); }
        }
    }

    private void verifyStage(Path stage, Map<String, Entry> desired) throws IOException {
        for (Entry entry : desired.values())
            if (!matches(checkedPath(stage, entry.wire()), entry.size, entry.hash))
                throw new IOException("Контрольная сумма загруженного файла не совпала: " + entry.path + ". Комплект не активирован.");
        Set<String> expected = new HashSet<>();
        for (Entry e : desired.values()) if (e.path.startsWith("mods/") && e.mode.equals("managed")) expected.add(e.path);
        Set<String> actual = jarPaths(stage.resolve("managed"));
        if (!actual.equals(expected)) throw new IOException("Состав JAR в подготовленном выпуске не совпал с описанием.");
    }

    private void harvest(Path stage, Map<String, Entry> entries) throws IOException {
        Path cache = checkedPath(home, "cache"); Files.createDirectories(cache);
        for (Entry entry : entries.values()) {
            Path source = checkedPath(stage, entry.wire());
            if (!matches(source, entry.size, entry.hash)) continue;
            Path destination = checkedPath(cache, entry.hash);
            if (!matches(destination, entry.size, entry.hash)) copyAtomic(source, destination);
        }
    }

    private void activate(Path stage, Pointer pointer, byte[] manifest, Installed old,
                          LinkedHashMap<String, Entry> desired) throws Exception {
        assertNoGame();
        LinkedHashMap<String, Change> changes = new LinkedHashMap<>();
        for (Entry entry : old.entries.values()) {
            Entry next = desired.get(entry.path);
            if (entry.mode.equals("managed") && next == null && Files.exists(checkedPath(game, entry.path)))
                changes.put(entry.path, change(entry.path, "-", entry.mode));
        }
        Set<String> seenDefaults = new HashSet<>(old.defaults);
        for (Entry entry : desired.values()) {
            Path live = checkedPath(game, entry.path);
            if (entry.mode.equals("managed")) {
                if (!matches(live, entry.size, entry.hash)) changes.put(entry.path, change(entry.path, entry.hash, entry.mode));
            } else {
                boolean seen = seenDefaults.contains(entry.path);
                seenDefaults.add(entry.path);
                if (!seen && !Files.exists(live, LinkOption.NOFOLLOW_LINKS))
                    changes.put(entry.path, change(entry.path, entry.hash, entry.mode));
            }
        }
        Properties next = new Properties();
        next.setProperty("format.version", "1");
        next.setProperty("release", pointer.revision); next.setProperty("pack.sha256", pointer.packHash);
        next.setProperty("files.sha256", pointer.filesHash);
        next.setProperty("manifest.base64", Base64.getEncoder().encodeToString(manifest));
        next.setProperty("defaults.base64", Base64.getEncoder().encodeToString(
            String.join("\n", new TreeSet<>(seenDefaults)).getBytes(StandardCharsets.UTF_8)));
        byte[] nextState = propertiesBytes(next);
        long preimages = 0, largestWrite = nextState.length;
        for (Change c : changes.values()) {
            if (c.existed) {
                long size = Files.size(checkedPath(game, c.path));
                preimages += size; largestWrite = Math.max(largestWrite, size);
            }
            Entry desiredFile = desired.get(c.path);
            if (desiredFile != null) largestWrite = Math.max(largestWrite, desiredFile.size);
        }
        if (Files.getFileStore(game).getUsableSpace() < preimages + largestWrite + 64L * 1024 * 1024)
            throw new IOException("Недостаточно места для резервной копии и безопасного отката. Действующий комплект не изменён.");
        Path preparation = home.resolve("preparing-" + UUID.randomUUID()); Files.createDirectory(preparation);
        Properties journal = new Properties();
        journal.setProperty("format.version", "1"); journal.setProperty("target", pointer.revision);
        journal.setProperty("next.state.sha256", hash(nextState));
        journal.setProperty("count", Integer.toString(changes.size()));
        Path installed = checkedPath(home, "installed.properties");
        boolean stateExisted = Files.exists(installed, LinkOption.NOFOLLOW_LINKS);
        journal.setProperty("state.existed", Boolean.toString(stateExisted));
        if (stateExisted) {
            byte[] previous = readFile(installed, MAX_STATE);
            writeAtomic(preparation.resolve("previous.properties"), previous);
            journal.setProperty("state.sha256", hash(previous));
        }
        int index = 0;
        for (Change c : changes.values()) {
            String key = "entry." + index++ + ".";
            journal.setProperty(key + "path", c.path); journal.setProperty(key + "mode", c.mode);
            journal.setProperty(key + "existed", Boolean.toString(c.existed));
            journal.setProperty(key + "before", c.beforeHash); journal.setProperty(key + "after", c.afterHash);
            if (c.existed) copyAtomic(checkedPath(game, c.path), checkedPath(preparation.resolve("before"), c.path));
        }
        writeAtomic(preparation.resolve("journal.properties"), propertiesBytes(journal));
        Path transaction = checkedPath(home, "transaction");
        if (Files.exists(transaction)) throw new IOException("Незавершённое обновление требует восстановления.");
        moveAtomic(preparation, transaction); // Complete preimages are durable before the first live change.
        boolean committed = false;
        try {
            int written = 0;
            for (Change c : changes.values()) {
                Path path = checkedPath(game, c.path);
                if (c.existed ? !matches(path, -1, c.beforeHash) : Files.exists(path, LinkOption.NOFOLLOW_LINKS))
                    throw new IOException("Файл изменился во время подготовки: " + c.path + ". Новые личные данные сохранены.");
                if (c.afterHash.equals("-")) { Files.delete(path); forceDirectory(path.getParent()); }
                else if (c.existed) copyAtomic(checkedPath(stage, desired.get(c.path).wire()), path);
                else copyNewAtomic(checkedPath(stage, desired.get(c.path).wire()), path);
                written++;
                // Deliberate process death is reachable only through an explicit JVM test property.
                int crash = Integer.getInteger("aethernum.test.crashAfterWrites", -1);
                if (crash == written) Runtime.getRuntime().halt(87);
            }
            if (!liveMatches(desired)) throw new IOException("Проверка активированного комплекта не прошла.");
            rejectUnknownJars(desired);
            writeAtomic(installed, nextState);
            writeAtomic(transaction.resolve("COMMITTED"), hash(nextState).getBytes(StandardCharsets.US_ASCII));
            committed = true;
        } catch (Exception ex) {
            try { rollback(transaction, journal); }
            catch (Exception rollbackError) {
                throw new IOException("Обновление прервано; автоматический откат не завершён. Повтори sync. Игра заблокирована.");
            }
            throw ex;
        } finally {
            if (committed) archiveTransaction(transaction, pointer.revision);
        }
    }

    private Change change(String path, String after, String mode) throws IOException {
        Path live = checkedPath(game, path);
        boolean exists = Files.exists(live, LinkOption.NOFOLLOW_LINKS);
        if (exists && !Files.isRegularFile(live, LinkOption.NOFOLLOW_LINKS))
            throw new IOException("Ожидался обычный файл: " + path);
        return new Change(path, exists, exists ? hash(live) : "-", after, mode);
    }

    private void recover() throws IOException {
        Path transaction = checkedPath(home, "transaction");
        if (!Files.exists(transaction)) return;
        Properties journal = readProperties(checkedPath(transaction, "journal.properties"), MAX_STATE);
        if (Files.exists(checkedPath(transaction, "COMMITTED"))) {
            Installed installed = loadInstalled();
            String expected = journal.getProperty("next.state.sha256", "");
            String committed = new String(readFile(transaction.resolve("COMMITTED"), 128), StandardCharsets.US_ASCII);
            if (installed == null || !expected.equals(committed) || !matches(home.resolve("installed.properties"), -1, expected)
                    || !liveMatches(installed.entries))
                throw new IOException("Состояние завершённой транзакции повреждено. Сохранены файлы и резервная копия.");
            rejectUnknownJars(installed.entries);
            archiveTransaction(transaction, journal.getProperty("target", "unknown"));
        } else {
            rollback(transaction, journal);
            System.out.println("Codex Aethernum: незавершённое обновление восстановлено; прежний комплект цел.");
        }
    }

    private List<Change> journalChanges(Properties journal) throws IOException {
        if (!"1".equals(journal.getProperty("format.version"))) throw new IOException("Неверный журнал обновления.");
        int count;
        try { count = Integer.parseInt(journal.getProperty("count", "-1")); }
        catch (NumberFormatException ex) { throw new IOException("Неверный размер журнала обновления."); }
        if (count < 0 || count > 10000) throw new IOException("Неверный размер журнала обновления.");
        List<Change> result = new ArrayList<>(); Set<String> names = new HashSet<>();
        for (int i = 0; i < count; i++) {
            String k = "entry." + i + ".", path = journal.getProperty(k + "path", ""), mode = journal.getProperty(k + "mode", "");
            validatePolicy(path, mode);
            String before = journal.getProperty(k + "before", ""), after = journal.getProperty(k + "after", "");
            if ((!before.equals("-") && !SHA.matcher(before).matches()) || (!after.equals("-") && !SHA.matcher(after).matches())
                    || !names.add(path.toLowerCase(Locale.ROOT))) throw new IOException("Повреждён журнал файлов обновления.");
            String flag = journal.getProperty(k + "existed", "");
            if (!Set.of("true", "false").contains(flag)) throw new IOException("Повреждён журнал файлов обновления.");
            boolean existed = "true".equals(flag);
            if (existed == before.equals("-")) throw new IOException("Повреждены сведения о прежнем файле.");
            result.add(new Change(path, existed, before, after, mode));
        }
        return result;
    }

    private void rollback(Path transaction, Properties journal) throws IOException {
        List<Change> entries = journalChanges(journal);
        // Validate every preimage and any unexpected external edits before touching live files.
        for (Change c : entries) {
            if (c.existed && !matches(checkedPath(transaction.resolve("before"), c.path), -1, c.beforeHash))
                throw new IOException("Резервная копия управляемого файла повреждена: " + c.path);
            Path live = checkedPath(game, c.path);
            if (!Files.exists(live, LinkOption.NOFOLLOW_LINKS) && c.existed && !c.afterHash.equals("-"))
                throw new IOException("После обрыва удалён файл " + c.path + ". Требуется проверка.");
            if (Files.exists(live, LinkOption.NOFOLLOW_LINKS)) {
                if (!Files.isRegularFile(live, LinkOption.NOFOLLOW_LINKS)) throw new IOException("Неверный тип файла при откате.");
                String actual = hash(live);
                if (!actual.equals(c.beforeHash) && !actual.equals(c.afterHash))
                    throw new IOException("После обрыва изменён файл " + c.path + ". Он сохранён; требуется проверка.");
            }
        }
        String stateFlag = journal.getProperty("state.existed", "");
        if (!Set.of("true", "false").contains(stateFlag) || !SHA.matcher(journal.getProperty("next.state.sha256", "")).matches()
                || ("true".equals(stateFlag) && !SHA.matcher(journal.getProperty("state.sha256", "")).matches())
                || ("false".equals(stateFlag) && journal.containsKey("state.sha256")))
            throw new IOException("Повреждён журнал состояния клиента.");
        if ("true".equals(stateFlag)
                && !matches(checkedPath(transaction, "previous.properties"), -1, journal.getProperty("state.sha256", "")))
            throw new IOException("Повреждена резервная копия состояния клиента.");
        Path liveState = checkedPath(home, "installed.properties");
        if (Files.exists(liveState, LinkOption.NOFOLLOW_LINKS)) {
            String actual = hash(liveState);
            if (!("true".equals(stateFlag) && actual.equals(journal.getProperty("state.sha256", "")))
                    && !actual.equals(journal.getProperty("next.state.sha256")))
                throw new IOException("После обрыва изменено состояние клиента. Оно сохранено.");
        } else if ("true".equals(stateFlag)) throw new IOException("После обрыва удалено состояние клиента.");
        Collections.reverse(entries);
        for (Change c : entries) {
            Path live = checkedPath(game, c.path);
            if (c.existed) copyAtomic(checkedPath(transaction.resolve("before"), c.path), live);
            else { Files.deleteIfExists(live); forceDirectory(live.getParent()); }
        }
        Path installed = checkedPath(home, "installed.properties");
        if ("true".equals(journal.getProperty("state.existed")))
            copyAtomic(transaction.resolve("previous.properties"), installed);
        else { Files.deleteIfExists(installed); forceDirectory(installed.getParent()); }
        archiveTransaction(transaction, "rolled-back");
    }

    private void archiveTransaction(Path transaction, String suffix) throws IOException {
        if (!suffix.matches("[a-z0-9-]{1,40}")) throw new IOException("Неверный идентификатор резервной копии.");
        Path history = checkedPath(home, "history"); Files.createDirectories(history);
        moveAtomic(transaction, history.resolve(System.currentTimeMillis() + "-" + suffix + "-" + UUID.randomUUID()));
    }

    private int run(String[] args) throws Exception {
        if (args.length == 0) throw new IOException("Prism не передал комплектную Java и игровые аргументы.");
        assertNoGame();
        if (Files.exists(checkedPath(home, "transaction")))
            throw new IOException("Есть незавершённое обновление. Сначала выполни обычный запуск с проверкой.");
        Installed installed = loadInstalled();
        if (installed == null || !liveMatches(installed.entries)) throw new IOException("Клиент ещё не принят или его файлы повреждены. Нужна проверка sync.");
        rejectUnknownJars(installed.entries);
        if (!same(installed.properties, pointer()))
            throw new IOException("Семейный сервер перешёл на другой выпуск. Повтори обычный запуск для обновления.");
        ProcessBuilder builder = new ProcessBuilder(args).directory(game.toFile()).inheritIO();
        for (String key : List.of("LD_LIBRARY_PATH", "LD_PRELOAD", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"))
            builder.environment().remove(key);
        Process child = builder.start();
        Thread hook = new Thread(() -> {
            if (child.isAlive()) {
                child.destroy();
                try { if (!child.waitFor(10, TimeUnit.SECONDS)) child.destroyForcibly(); }
                catch (InterruptedException ex) { Thread.currentThread().interrupt(); }
            }
        }, "aethernum-game-shutdown");
        Runtime.getRuntime().addShutdownHook(hook);
        try { return child.waitFor(); }
        finally { Runtime.getRuntime().removeShutdownHook(hook); }
    }

    private void assertNoGame() throws IOException { assertNoGame(game); }

    private static void assertNoGame(Path game) throws IOException {
        String root = normalized(game.toString()), instance = normalized(game.getParent().toString());
        long self = ProcessHandle.current().pid();
        boolean found = ProcessHandle.allProcesses().anyMatch(p -> {
            if (p.pid() == self || !p.isAlive()) return false;
            String executable = p.info().command().orElse("").toLowerCase(Locale.ROOT);
            if (!(executable.endsWith("java") || executable.endsWith("java.exe") || executable.endsWith("javaw.exe"))) return false;
            String[] a = p.info().arguments().orElse(new String[0]);
            for (int i = 0; i < a.length; i++) {
                if (a[i].equals("--gameDir") && i + 1 < a.length && normalized(a[i + 1]).equals(root)) return true;
                if (a[i].startsWith("--gameDir=") && normalized(a[i].substring(10)).equals(root)) return true;
                if (a[i].startsWith("-Djava.library.path=") && normalized(a[i].substring(20)).startsWith(instance + "/")) return true;
            }
            return false;
        });
        if (found) throw new IOException("Minecraft этого профиля ещё работает. Обновление отложено до выхода из игры.");
    }

    private static String normalized(String text) {
        try { return Path.of(text).toAbsolutePath().normalize().toString().replace('\\', '/').toLowerCase(Locale.ROOT); }
        catch (InvalidPathException ex) { return ""; }
    }

    private void status() throws IOException {
        Installed installed = loadInstalled();
        System.out.println(installed == null ? "Codex Aethernum: профиль ещё не подключён к управляемому выпуску."
            : "Codex Aethernum: установлен выпуск " + installed.properties.getProperty("release")
                + "; управляемых файлов: " + installed.entries.values().stream().filter(e -> e.mode.equals("managed")).count());
    }

    private Installed loadInstalled() throws IOException {
        Path file = checkedPath(home, "installed.properties");
        if (!Files.exists(file, LinkOption.NOFOLLOW_LINKS)) return null;
        Properties p = readProperties(file, MAX_STATE);
        if (!"1".equals(p.getProperty("format.version")) || !REVISION.matcher(p.getProperty("release", "")).matches()
                || !SHA.matcher(p.getProperty("pack.sha256", "")).matches()
                || !SHA.matcher(p.getProperty("files.sha256", "")).matches()) throw new IOException("Состояние установленного клиента повреждено.");
        try {
            byte[] manifest = Base64.getDecoder().decode(p.getProperty("manifest.base64", ""));
            verifyBytes(manifest, p.getProperty("files.sha256"), "сохранённого состава");
            LinkedHashMap<String, Entry> entries = parseManifest(manifest);
            Set<String> defaults = new HashSet<>();
            String text = new String(Base64.getDecoder().decode(p.getProperty("defaults.base64", "")), StandardCharsets.UTF_8);
            if (!text.isEmpty()) for (String path : text.split("\n")) { validatePolicy(path, "default"); defaults.add(path); }
            return new Installed(p, entries, defaults);
        } catch (IllegalArgumentException ex) { throw new IOException("Состояние установленного клиента повреждено."); }
    }

    private boolean liveMatches(Map<String, Entry> entries) throws IOException {
        for (Entry entry : entries.values())
            if (entry.mode.equals("managed") && !matches(checkedPath(game, entry.path), entry.size, entry.hash)) return false;
        return true;
    }

    private void rejectUnknownJars(Map<String, Entry> entries) throws IOException {
        Set<String> expected = new HashSet<>();
        for (Entry entry : entries.values()) if (entry.mode.equals("managed") && entry.path.startsWith("mods/")) expected.add(entry.path);
        Set<String> actual = jarPaths(game);
        actual.removeAll(expected);
        if (!actual.isEmpty()) throw new IOException("Обнаружены неизвестные JAR: " + String.join(", ", new TreeSet<>(actual))
            + ". Они сохранены; перед обновлением требуется проверка состава.");
    }

    private static Set<String> jarPaths(Path root) throws IOException {
        Path mods = checkedPath(root, "mods"); Set<String> result = new HashSet<>(), cases = new HashSet<>();
        if (!Files.exists(mods, LinkOption.NOFOLLOW_LINKS)) return result;
        try (var stream = Files.walk(mods)) {
            for (Path path : stream.toList()) {
                if (Files.isSymbolicLink(path)) throw new IOException("Ссылка в каталоге модов недопустима.");
                if (Files.isRegularFile(path) && path.getFileName().toString().toLowerCase(Locale.ROOT).endsWith(".jar")) {
                    String relative = root.relativize(path).toString().replace('\\', '/');
                    if (!cases.add(relative.toLowerCase(Locale.ROOT))) throw new IOException("Дублирующиеся имена JAR с разным регистром.");
                    result.add(relative);
                }
            }
        }
        return result;
    }

    private static LinkedHashMap<String, Entry> union(Map<String, Entry> a, Map<String, Entry> b) {
        LinkedHashMap<String, Entry> result = new LinkedHashMap<>(a); result.putAll(b); return result;
    }

    private static boolean same(Properties p, Pointer target) {
        return target.revision.equals(p.getProperty("release")) && target.packHash.equals(p.getProperty("pack.sha256"))
            && target.filesHash.equals(p.getProperty("files.sha256"));
    }

    private static LinkedHashMap<String, Entry> parseManifest(byte[] bytes) throws IOException {
        if (bytes.length > MAX_MANIFEST) throw new IOException("Слишком большое описание состава.");
        LinkedHashMap<String, Entry> result = new LinkedHashMap<>(); Set<String> cases = new HashSet<>(); long total = 0;
        for (String line : new String(bytes, StandardCharsets.UTF_8).split("\n")) {
            if (line.isEmpty() || line.startsWith("#")) continue;
            String[] fields = line.split("\t", -1);
            if (fields.length != 4) throw new IOException("Неверная строка описания состава.");
            validatePolicy(fields[0], fields[3]); long size;
            try { size = Long.parseLong(fields[1]); }
            catch (NumberFormatException ex) { throw new IOException("Неверный размер файла сборки."); }
            if (size < 0 || size > MAX_FILE || !SHA.matcher(fields[2]).matches() || result.size() >= 10000
                    || !cases.add(fields[0].toLowerCase(Locale.ROOT)) || total > MAX_TOTAL - size)
                throw new IOException("Описание состава содержит недопустимые или повторные файлы.");
            total += size; result.put(fields[0], new Entry(fields[0], size, fields[2], fields[3]));
        }
        return result;
    }

    private static void validatePolicy(String path, String mode) throws IOException {
        validateRelative(path);
        String lower = path.toLowerCase(Locale.ROOT), first = lower.split("/", 2)[0];
        boolean mod = path.matches("mods/[^/]+\\.jar");
        if (PRIVATE_ROOTS.contains(first) || lower.equals("options.txt") || lower.startsWith("options")
                || lower.contains("accounts.json") || lower.contains("instance.cfg") || lower.contains("mmc-pack.json")
                || (!mod && (lower.contains("xaero") || lower.contains("journeymap") || lower.contains("voxelmap"))))
            throw new IOException("Личный файл запрещён в составе обновления: " + path);
        if (mode.equals("default")) {
            if (!(path.startsWith("config/") || path.startsWith("defaultconfigs/") || path.startsWith("kubejs/config/")
                    || path.startsWith("resourcepacks/CodexAethernum/")))
                throw new IOException("Недопустимый путь начальной настройки: " + path);
            return;
        }
        if (!mode.equals("managed")) throw new IOException("Неизвестная политика файла сборки.");
        boolean script = List.of("server_scripts/", "startup_scripts/", "client_scripts/", "assets/", "data/")
            .stream().anyMatch(prefix -> path.startsWith("kubejs/" + prefix));
        boolean mandatory = Set.of("config/coldsweat/main.toml", "config/toughasnails/thirst.toml",
            "config/toughasnails/temperature.toml", "config/sol_valheim_reforged-common.toml").contains(path)
            || (path.startsWith("config/almostunified/") && path.endsWith(".json"));
        if (!(mod || script || mandatory || path.startsWith("defaultconfigs/") || path.startsWith("resourcepacks/CodexAethernum/")))
            throw new IOException("Файл не относится к обязательным правилам сборки: " + path);
    }

    private static void validateRelative(String relative) throws IOException {
        if (relative.isEmpty() || relative.startsWith("/") || relative.contains("\\") || relative.contains(":")
                || relative.codePoints().anyMatch(c -> c < 32 || c == 127)) throw new IOException("Небезопасный путь файла.");
        for (String part : relative.split("/", -1)) {
            if (part.isEmpty() || part.equals(".") || part.equals("..") || part.endsWith(".") || part.endsWith(" ")
                    || WINDOWS_DEVICES.contains(part.toLowerCase(Locale.ROOT).split("\\.", 2)[0]))
                throw new IOException("Небезопасный путь файла.");
        }
    }

    private static Path checkedPath(Path root, String relative) throws IOException {
        validateRelative(relative); Path result = root.resolve(relative).normalize();
        if (!result.startsWith(root.normalize())) throw new IOException("Путь выходит за каталог профиля.");
        Path cursor = root;
        rejectLink(root);
        for (Path part : root.relativize(result)) {
            cursor = cursor.resolve(part);
            rejectLink(cursor);
        }
        return result;
    }

    private static Path javaExecutable() {
        return Path.of(System.getProperty("java.home"), "bin", System.getProperty("os.name").startsWith("Windows") ? "java.exe" : "java");
    }
    private static Properties readProperties(Path path, int maximum) throws IOException { return parseProperties(readFile(path, maximum)); }
    private static Properties parseProperties(byte[] bytes) throws IOException {
        Properties p = new Properties(); p.load(new StringReader(new String(bytes, StandardCharsets.UTF_8))); return p;
    }
    private static byte[] propertiesBytes(Properties p) throws IOException {
        StringWriter writer = new StringWriter(); p.store(writer, "Codex Aethernum family release"); return writer.toString().getBytes(StandardCharsets.UTF_8);
    }
    private static byte[] readFile(Path path, int maximum) throws IOException {
        if (!Files.isRegularFile(path, LinkOption.NOFOLLOW_LINKS) || Files.size(path) > maximum)
            throw new IOException("Обязательный служебный файл отсутствует или повреждён: " + path.getFileName());
        try (InputStream stream = Files.newInputStream(path)) { return readBounded(stream, maximum); }
    }
    private static byte[] readBounded(InputStream stream, int maximum) throws IOException {
        byte[] result = stream.readNBytes(maximum + 1);
        if (result.length > maximum) throw new IOException("Слишком большой служебный файл обновления.");
        return result;
    }
    private static void verifyBytes(byte[] data, String expected, String label) throws IOException {
        if (!hash(data).equals(expected)) throw new IOException("Не совпала контрольная сумма " + label + ". Комплект не изменён.");
    }
    private static boolean matches(Path path, long size, String expected) throws IOException {
        return Files.isRegularFile(path, LinkOption.NOFOLLOW_LINKS) && (size < 0 || Files.size(path) == size) && hash(path).equals(expected);
    }
    private static String hash(Path path) throws IOException {
        try (InputStream stream = Files.newInputStream(path)) {
            MessageDigest digest = sha256(); byte[] buffer = new byte[1024 * 1024]; int n;
            while ((n = stream.read(buffer)) != -1) digest.update(buffer, 0, n);
            return HexFormat.of().formatHex(digest.digest());
        }
    }
    private static String hash(byte[] bytes) { return HexFormat.of().formatHex(sha256().digest(bytes)); }
    private static MessageDigest sha256() {
        try { return MessageDigest.getInstance("SHA-256"); }
        catch (java.security.NoSuchAlgorithmException ex) { throw new IllegalStateException(ex); }
    }
    private static void copyAtomic(Path source, Path target) throws IOException {
        Files.createDirectories(target.getParent());
        Path temp = target.resolveSibling(".aethernum-write-" + UUID.randomUUID());
        try {
            Files.copy(source, temp);
            try (FileChannel channel = FileChannel.open(temp, StandardOpenOption.WRITE)) { channel.force(true); }
            moveAtomic(temp, target);
        } finally { Files.deleteIfExists(temp); }
    }
    private static void copyNewAtomic(Path source, Path target) throws IOException {
        Files.createDirectories(target.getParent());
        Path temp = target.resolveSibling(".aethernum-write-" + UUID.randomUUID());
        try {
            Files.copy(source, temp);
            try (FileChannel channel = FileChannel.open(temp, StandardOpenOption.WRITE)) { channel.force(true); }
            // An atomic hardlink creation refuses a concurrently created personal
            // file. The temporary inode is a NEW COPY, never a link to live/cache.
            try { Files.createLink(target, temp); }
            catch (UnsupportedOperationException ex) {
                throw new IOException("Файловая система не поддерживает безопасное создание файла. Нужен локальный NTFS/ext4/Btrfs.");
            }
            Files.delete(temp);
            forceDirectory(target.getParent());
        } finally { Files.deleteIfExists(temp); }
    }
    private static void writeAtomic(Path target, byte[] data) throws IOException {
        Files.createDirectories(target.getParent()); Path temp = target.resolveSibling(".aethernum-write-" + UUID.randomUUID());
        try {
            try (FileChannel channel = FileChannel.open(temp, StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE)) {
                ByteBuffer buffer = ByteBuffer.wrap(data); while (buffer.hasRemaining()) channel.write(buffer); channel.force(true);
            }
            moveAtomic(temp, target);
        } finally { Files.deleteIfExists(temp); }
    }
    private static void moveAtomic(Path source, Path target) throws IOException {
        try { Files.move(source, target, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING); }
        catch (AtomicMoveNotSupportedException ex) { throw new IOException("Файловая система не поддерживает безопасную активацию. Нужен локальный диск."); }
        // POSIX directory fsync orders renames. Windows does not expose directory fsync through FileChannel.
        for (Path directory : new LinkedHashSet<>(List.of(source.getParent(), target.getParent()))) {
            forceDirectory(directory);
        }
    }
    private static void forceDirectory(Path directory) throws IOException {
        try (FileChannel channel = FileChannel.open(directory, StandardOpenOption.READ)) { channel.force(true); }
        catch (AccessDeniedException | UnsupportedOperationException ignored) { /* Windows platform limitation. */ }
    }
    private static void rejectLink(Path path) throws IOException {
        if (Files.exists(path, LinkOption.NOFOLLOW_LINKS)) {
            BasicFileAttributes attrs = Files.readAttributes(path, BasicFileAttributes.class, LinkOption.NOFOLLOW_LINKS);
            if (attrs.isSymbolicLink() || attrs.isOther())
                throw new IOException("Ссылка или специальный объект в управляемом пути недопустимы.");
        }
    }
    private static void deleteTree(Path root) throws IOException {
        if (!Files.exists(root, LinkOption.NOFOLLOW_LINKS)) return;
        Files.walkFileTree(root, new SimpleFileVisitor<>() {
            public FileVisitResult visitFile(Path file, BasicFileAttributes attrs) throws IOException { Files.delete(file); return FileVisitResult.CONTINUE; }
            public FileVisitResult postVisitDirectory(Path dir, IOException error) throws IOException {
                if (error != null) throw error; Files.delete(dir); return FileVisitResult.CONTINUE;
            }
        });
    }
}
