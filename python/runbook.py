
import os
from dotenv import load_dotenv
from pathlib import Path
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]

# Load environment variables from notebooks/.env first (deployment-aligned),
# then fall back to default .env lookup.
env_file = REPO_ROOT / "notebooks" / ".env"
if env_file.exists():
    load_dotenv(dotenv_path=env_file)
else:
    load_dotenv()

# Load and validate Azure AI Services configs
AZURE_AI_SERVICE_ENDPOINT = os.getenv("AZURE_AI_SERVICE_ENDPOINT")
AZURE_AI_SERVICE_API_VERSION = os.getenv("AZURE_AI_SERVICE_API_VERSION") or "2024-12-01-preview"
AZURE_DOCUMENT_INTELLIGENCE_API_VERSION = os.getenv("AZURE_DOCUMENT_INTELLIGENCE_API_VERSION") or "2024-11-30"

# Load and validate Azure OpenAI configs
AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT")
AZURE_OPENAI_CHAT_DEPLOYMENT_NAME = (
    os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT_NAME")
    or os.getenv("MODEL_DEPLOYMENT_NAME")
    or "gpt-4o"
)
AZURE_OPENAI_CHAT_API_VERSION = os.getenv("AZURE_OPENAI_CHAT_API_VERSION") or "2024-08-01-preview"
AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME = (
    os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME")
    or os.getenv("EMBEDDING_MODEL_DEPLOYMENT_NAME")
    or "text-embedding-3-large"
)
AZURE_OPENAI_EMBEDDING_API_VERSION = os.getenv("AZURE_OPENAI_EMBEDDING_API_VERSION") or "2023-05-15"

# Load and validate Azure Search Services configs
AZURE_SEARCH_ENDPOINT = os.getenv("AZURE_SEARCH_ENDPOINT")
AZURE_SEARCH_INDEX_NAME = os.getenv("AZURE_SEARCH_INDEX_NAME") or "sample-doc-index"
AZURE_SEARCH_KEY = os.getenv("AZURE_SEARCH_KEY")
RUNBOOK_MAX_DOCS = int(os.getenv("RUNBOOK_MAX_DOCS", "0"))

from langchain_classic import hub
from langchain_openai import AzureChatOpenAI
from langchain_openai import AzureOpenAIEmbeddings
from langchain_core.output_parsers import StrOutputParser
from langchain_core.runnables.passthrough import RunnablePassthrough
from langchain_text_splitters import MarkdownHeaderTextSplitter
from langchain_community.vectorstores.azuresearch import AzureSearch
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.documents.base import Document
import json
import sys
import uuid
import time
from dotenv import find_dotenv, load_dotenv
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.core.credentials import AzureKeyCredential
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient
from openai import RateLimitError

# Add the parent directory to the path to use shared modules
sys.path.append(str(REPO_ROOT))


def assert_search_access():
    if AZURE_SEARCH_KEY:
        search_credential = AzureKeyCredential(AZURE_SEARCH_KEY)
        auth_mode = "API key"
    else:
        search_credential = DefaultAzureCredential()
        auth_mode = "AAD"

    print(f"Validating Azure Search access using {auth_mode} auth...")
    client = SearchClient(
        endpoint=AZURE_SEARCH_ENDPOINT,
        index_name=AZURE_SEARCH_INDEX_NAME,
        credential=search_credential,
    )
    count = client.get_document_count()
    print(f"Search access OK. Current document count in '{AZURE_SEARCH_INDEX_NAME}': {count}")
    return client


def get_index_vector_dimension():
    if AZURE_SEARCH_KEY:
        index_credential = AzureKeyCredential(AZURE_SEARCH_KEY)
    else:
        index_credential = DefaultAzureCredential()
    index_client = SearchIndexClient(endpoint=AZURE_SEARCH_ENDPOINT, credential=index_credential)
    index = index_client.get_index(AZURE_SEARCH_INDEX_NAME)
    for field in index.fields:
        if field.name == "content_vector":
            return field.vector_search_dimensions
    return None


search_client = assert_search_access()
INDEX_VECTOR_DIMENSION = get_index_vector_dimension()
print(f"Index '{AZURE_SEARCH_INDEX_NAME}' vector dimension: {INDEX_VECTOR_DIMENSION}")
run_start = time.time()


from python.content_understanding_client import AzureContentUnderstandingClient
credential = DefaultAzureCredential()
token_provider = get_bearer_token_provider(credential, "https://cognitiveservices.azure.com/.default")
analyzer_configs = []
# Specify the folder path
folder_path = REPO_ROOT / "data"

# List all files in the folder
files = [file for file in folder_path.iterdir() if file.is_file()]

#Assign docs to the analyzers
for file in files:
    print(file.name.lower())
    if "application" in file.name.lower():
        config = {
            "id": "application-analyzer",
            "template_path": str(REPO_ROOT / "analyzer_templates/schema_application.json"),
            "location": file,
        }
    elif "statement" in file.name.lower():
        config = {
            "id": "statement-analyzer",
            "template_path": str(REPO_ROOT / "analyzer_templates/schema_bankstmt.json"),
            "location": file,
        }
    elif "ssn" in file.name.lower():
        config = {
            "id": "ssn-analyzer",
            "template_path": str(REPO_ROOT / "analyzer_templates/SSN_image.json"),
            "location": file,
        }
    elif ".pdf" in file.suffix.lower():
        config = {
            "id": "pdf-analyzer",
            "template_path": str(REPO_ROOT / "analyzer_templates/content_document.json"),
            "location": file,
        }
    else: 
        print(f"We do not currently handle {file.suffix} file types that are not a statement, application, or ssn.")
        print("------------------")

        continue
    print(f"Assigned {file.name} to analyzer {config['id']}")
    print("------------------")

    analyzer_configs.append(config)


# Create Content Understanding client
content_understanding_client = AzureContentUnderstandingClient(
    endpoint=AZURE_AI_SERVICE_ENDPOINT,
    api_version=AZURE_AI_SERVICE_API_VERSION,
    token_provider=token_provider,
    x_ms_useragent="azure-ai-content-understanding-python/content_extraction", # This header is used for sample usage telemetry, please comment out this line if you want to opt out.
)

# Iterate through each config and create an analyzer
create_start = time.time()
for analyzer in analyzer_configs:
    analyzer_id = analyzer["id"]
    template_path = analyzer["template_path"]

    try: 
        try:
            content_understanding_client.get_analyzer_detail_by_id(analyzer_id)
            print(f"Analyzer already exists: {analyzer_id}, skipping creation.")
            print("------------------")

            continue
        except Exception as e:
            # Create the analyzer using the content understanding client
            response = content_understanding_client.begin_create_analyzer(
                analyzer_id=analyzer_id,
                analyzer_template_path=template_path
            )
            result = content_understanding_client.poll_result(response)
            print(f"Successfully created analyzer: {analyzer_id}")
            print("------------------")
    except Exception as e:
            print(f"Failed to create analyzer: {analyzer_id}")
            print(f"Error: {e}")
print(f"Analyzer create/check stage completed in {time.time() - create_start:.1f}s")


#Iterate through each analyzer created and analyze content for each modality

analyzer_results =[]
extracted_markdown = []
analyzer_content = []
analyze_start = time.time()
for analyzer in analyzer_configs:
    analyzer_id = analyzer["id"]
    template_path = analyzer["template_path"]
    file_location = analyzer["location"]
    try:
           # Analyze content
            response = content_understanding_client.begin_analyze(analyzer_id, file_location)
            result = content_understanding_client.poll_result(response)
            analyzer_results.append({"id":analyzer_id, "result": result["result"]})
            analyzer_content.append({"id": analyzer_id, "content": result["result"]["contents"]})
                       
    except Exception as e:
            print(e)
            if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
                try:
                    print("HTTP error response:", e.response.text)
                except Exception:
                    pass
            print("Error in creating analyzer. Please double-check your analysis settings.\nIf there is a conflict, you can delete the analyzer and then recreate it, or move to the next cell and use the existing analyzer.")
            print("------------------")
print(f"Analyze stage completed in {time.time() - analyze_start:.1f}s")

print("Analyzer Results:")
for analyzer_result in analyzer_results:
    print(f"Analyzer ID: {analyzer_result['id']}")
    print(json.dumps(analyzer_result["result"], indent=2))
    print("------------------")
            

# print("Analyzer Content:")
# for content in analyzer_content:
#     print(f"Content ID: {content['id']}")
#     print(json.dumps(content["content"], indent=2))   
# Delete the analyzer if it is no longer needed
#content_understanding_client.delete_analyzer(ANALYZER_ID)

    # Configure langchain text splitting settings
from langchain_text_splitters import CharacterTextSplitter


EMBEDDING_CHUNK_SIZE = 512
EMBEDDING_CHUNK_OVERLAP = 10
# Split the document into chunks base on markdown headers.
headers_to_split_on = [
    ("#", "Header 1"),
    ("##", "Header 2"),
    ("###", "Header 3"),
    ("####", "Header 4"),
    ("#####", "Header 5"),
    ("######", "Header 6"),
    ("#######", "Header 7"),
    ("########", "Header 8"),
    ("#########", "Header 9"),
]
def convert_values_to_strings(json_obj):
    return [str(value) for value in json_obj]

#process all content and convert to string      
def process_allJSON_content(all_content):
    output = []
    i=0
    for content in all_content:
        print(f"Processing element : " + str(i) + " content ID: " + str(content['id']))
        if "pdf-analyzer" in content['id']:
            text_splitter = MarkdownHeaderTextSplitter(headers_to_split_on=headers_to_split_on)
            # text_splitter = CharacterTextSplitter.from_tiktoken_encoder(
            #     encoding_name="cl100k_base", chunk_size=EMBEDDING_CHUNK_SIZE, chunk_overlap=EMBEDDING_CHUNK_OVERLAP
            # )
            docs_string = analyzer_content[i]['content'][0]['markdown']
            docs_splits1 = text_splitter.split_text(docs_string)
            # Wrap the strings as Document objects for consistency
            #docs_splits1 = [Document(page_content=v) for v in docs_splits1]
            # for doc in docs_splits1:
            #     print(f"doc content", doc.page_content)    
            output += docs_splits1

            #check output after processing document analyzer content
            print("After processing pdf analyzer content: " + str(i)+", there are " + str(len(output)) + " documents.")
        else:
        # Initialize empty list to store string of all content
            document_splits = [
                "This is a json string representing a document with text and metadata for the file located in "+str(analyzer_configs[i]["location"])+" "
                + v 
                + "```"
                for v in convert_values_to_strings(all_content[i]["content"])
            ]
            docs = [Document(page_content=v) for v in document_splits]
            output += docs
        i+=1
    
    return output

all_splits = process_allJSON_content(analyzer_content)

if RUNBOOK_MAX_DOCS > 0:
    all_splits = all_splits[:RUNBOOK_MAX_DOCS]
    print(f"RUNBOOK_MAX_DOCS set. Limiting indexing workload to {len(all_splits)} document(s).")

print("There are " + str(len(all_splits)) + " documents.") 
if len(all_splits) == 0:
    raise RuntimeError("No chunks produced for indexing. Upstream analyze/preprocess failed or returned empty content.")
#Print the content of all doc splits
# for doc in all_splits:
#     print(f"doc content", doc.page_content)

print("AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME: " + AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME)
print("AZURE_OPENAI_EMBEDDING_API_VERSION: " + AZURE_OPENAI_EMBEDDING_API_VERSION)
print("AZURE_OPENAI_ENDPOINT: " + AZURE_OPENAI_ENDPOINT)
print("AZURE_SEARCH_ENDPOINT: " + AZURE_SEARCH_ENDPOINT)
print("AZURE_SEARCH_INDEX_NAME: " + AZURE_SEARCH_INDEX_NAME)

# Embed the splitted documents and insert into Azure Search vector store
def embed_and_index_chunks(docs):
    selected_embedding_deployment = AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME

    def build_embeddings(deployment_name):
        return AzureOpenAIEmbeddings(
            azure_deployment=deployment_name,
            openai_api_version=AZURE_OPENAI_EMBEDDING_API_VERSION,
            azure_endpoint=AZURE_OPENAI_ENDPOINT,
            azure_ad_token_provider=token_provider,
        )

    aoai_embeddings = build_embeddings(selected_embedding_deployment)

    # Validate embedding dimension matches index vector field dimension.
    if INDEX_VECTOR_DIMENSION:
        sample_dim = len(aoai_embeddings.embed_query("dimension check"))
        if sample_dim != INDEX_VECTOR_DIMENSION:
            fallback = None
            if INDEX_VECTOR_DIMENSION == 3072:
                fallback = os.getenv("EMBEDDING_DEPLOYMENT_3072", "text-embedding-3-large")
            elif INDEX_VECTOR_DIMENSION == 1536:
                fallback = os.getenv("EMBEDDING_DEPLOYMENT_1536", "text-embedding-ada-002")

            if fallback and fallback != selected_embedding_deployment:
                print(
                    f"Embedding dimension mismatch ({sample_dim} vs index {INDEX_VECTOR_DIMENSION}). "
                    f"Switching deployment from '{selected_embedding_deployment}' to '{fallback}'."
                )
                selected_embedding_deployment = fallback
                aoai_embeddings = build_embeddings(selected_embedding_deployment)
                sample_dim = len(aoai_embeddings.embed_query("dimension check"))

            if sample_dim != INDEX_VECTOR_DIMENSION:
                raise RuntimeError(
                    f"Embedding/index dimension mismatch: deployment '{selected_embedding_deployment}' returns {sample_dim}, "
                    f"but index '{AZURE_SEARCH_INDEX_NAME}' expects {INDEX_VECTOR_DIMENSION}. "
                    "Use a matching embedding deployment or recreate the index with matching dimensions."
                )

    print(f"Using embedding deployment: {selected_embedding_deployment}")

    aoai_embeddings = AzureOpenAIEmbeddings(
        azure_deployment=selected_embedding_deployment,
        openai_api_version=AZURE_OPENAI_EMBEDDING_API_VERSION,  # e.g., "2023-12-01-preview"
        azure_endpoint=AZURE_OPENAI_ENDPOINT,
        azure_ad_token_provider=token_provider
    )

    def embed_with_retry(text, max_retries=8):
        delay = 5
        for attempt in range(1, max_retries + 1):
            try:
                return aoai_embeddings.embed_query(text)
            except RateLimitError as error:
                if attempt == max_retries:
                    raise
                print(f"Embedding rate-limited (attempt {attempt}/{max_retries}). Retrying in {delay}s...")
                time.sleep(delay)
                delay = min(delay * 2, 60)

    vector_store: AzureSearch = AzureSearch(
        azure_search_endpoint=AZURE_SEARCH_ENDPOINT,
        azure_search_key=AZURE_SEARCH_KEY,
        index_name=AZURE_SEARCH_INDEX_NAME,
        embedding_function=embed_with_retry
    )
    before_count = search_client.get_document_count()
    print(f"Index '{AZURE_SEARCH_INDEX_NAME}' document count before upload: {before_count}")
    vector_store.add_documents(documents=docs)
    after_count = search_client.get_document_count()
    print(f"Index '{AZURE_SEARCH_INDEX_NAME}' document count after upload: {after_count}")
    return vector_store


# embed and index the docs:
vector_store = embed_and_index_chunks(all_splits)
print(f"Runbook completed in {time.time() - run_start:.1f}s")