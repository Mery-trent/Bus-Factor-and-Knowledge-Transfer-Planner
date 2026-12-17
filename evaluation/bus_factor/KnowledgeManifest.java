// Sidecar only: invoke the built, unchanged baseline classes to expose its files.
import java.util.*;
import java.lang.reflect.Method;
import java.nio.file.*;
import java.nio.charset.StandardCharsets;
import aserg.gtf.GitTruckFactor;
import aserg.gtf.task.extractor.*;
import aserg.gtf.task.DOACalculator;
import aserg.gtf.task.NewAliasHandler;
import aserg.gtf.model.*;
import aserg.gtf.util.*;

class KnowledgeManifest {
  public static void main(String[] args) throws Exception {
    String path = args[0] + "/", name = args[1];
    GitTruckFactor.loadConfiguration();
    Map<String,LogCommitInfo> commits = new GitLogExtractor(path,name).execute();
    Map<String,List<LineInfo>> aliases = FileInfoReader.getFileInfo("repo_info/alias.txt");
    commits = new NewAliasHandler(aliases.get(name)).execute(name,commits);
    List<NewFileInfo> files = new FileInfoExtractor(path,name).execute();
    files = new LinguistExtractor(path,name).setNotLinguist(files);
    Map<String,List<LineInfo>> filters = FileInfoReader.getFileInfo("repo_info/filtered-files.txt");
    Method filter = GitTruckFactor.class.getDeclaredMethod("applyFilterFiles",List.class,List.class);
    filter.setAccessible(true);
    if (filters.containsKey(name)) filter.invoke(null,filters.get(name),files);
    var repository = new DOACalculator(path,name,commits.values(),files).execute();
    List<String> paths = new ArrayList<>();
    for (var file: repository.getFiles()) paths.add(file.getPath());
    Collections.sort(paths);
    Files.write(Path.of(args[2]),paths,StandardCharsets.UTF_8);
    System.out.println("MANIFEST_FILES="+paths.size());
  }
}
